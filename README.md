# 智购助手 · shop-copilot

> **双语言企业级电商智能导购与售后 Multi-Agent 平台**  
> Java 业务中台（Spring Boot 3 + Spring AI MCP Server）× Python AI 编排（FastAPI + LangGraph + Hybrid RAG）× Vue 3 流式前端

---

## 1. 系统架构

```mermaid
flowchart TB
    subgraph client["用户端 · frontend"]
        UI["Vue 3 + TypeScript 客服工作台<br/>(Nginx 反向代理 · SSE 无缓冲流式)"]
    end
    subgraph py["AI 编排运行时 · agent-runtime (Python 3.13)"]
        GR["前置护栏<br/>敏感词/注入拦截 · 资金二次确认"]
        LG["LangGraph 多 Agent 状态机<br/>Supervisor 路由 · 导购 / 订单售后 / 问答"]
        RAG["Hybrid RAG 引擎<br/>pgvector + jieba BM25 + RRF"]
        LLM["LLM 统一客户端<br/>三态熔断 · 抖动退避 · 流中断估算"]
        MT["可观测与监控<br/>Langfuse Trace · /metrics (Prometheus)"]
    end
    subgraph java["业务服务层 · business-api (Java 17)"]
        MCP["Spring AI MCP Server<br/>(Streamable HTTP /mcp)"]
        SB["Spring Boot 3 领域服务<br/>商品缓存 · 状态机 · 行锁防超卖 · 滑动限流"]
    end
    subgraph infra["基础设施 · Docker Compose + 本地 Ollama"]
        MY[("MySQL 8.4<br/>shop / agent")]
        RD[("Redis 7.4<br/>缓存 / 限流 / 幂等")]
        PG[("PG 16 + pgvector<br/>1024维 HNSW")]
        MQ[["RocketMQ 5.3.1<br/>订单播报 / 增量向量"]]
        OL["Ollama (bge-m3)<br/>本地 1024 维向量化"]
    end

    UI <-- "SSE / HTTP" --> GR
    GR --> LG
    LG --> LLM
    LG --> RAG
    LG -- "MCP 协议" --> MCP
    MCP --> SB
    SB --> MY
    SB --> RD
    RAG --> PG
    RAG --> OL
    SB -. "afterCommit 异步事件" .-> MQ
    MQ -. "消费通知 & 增量同步" .-> GR
```

---

## 2. 核心工程亮点

- **双语言隔离与 MCP 标准解耦**：核心交易、库存并发与资金金额计算全收口在 Java（[business-api/](file:///Users/guoke/IdeaProjects/shop-copilot/business-api)），AI 编排与 RAG 全收口在 Python（[agent-runtime/](file:///Users/guoke/IdeaProjects/shop-copilot/agent-runtime)），两侧通过 **Spring AI MCP Server（Streamable HTTP）** 动态发现与最小权限白名单通信，杜绝跨语言硬编码胶水代码。
- **LangGraph 多 Agent 协作**：Supervisor 意图路由支持单域直出（零额外汇总延迟）与跨域 2 步接力协作（`order_aftersale → guide → synthesize`），配合自定义事件流透出进度与流式吐字。
- **混合检索（Hybrid RAG）与三道防幻觉护栏**：本地 Ollama `bge-m3` + `pgvector` HNSW 向量检索与 `jieba` BM25 关键词检索经 RRF 融合；平台规则问答强制 `[来源: 文档标题]` 溯源与检索硬阈值拦截；模糊语义选品（如“送长辈的健康礼物”）召回商品 ID 后**回源 Java 热缓存实时核验价格与库存**。
- **企业级稳定性与安全护栏**：大模型三态熔断器、带抖动退避防重试风暴、流式中断本地 Token 估算补报、规则兜底零 500 降级；敏感词/提示词注入前置短路拦截、**资金写操作（发起退款）代码级强制二次确认 + Redis 幂等防重**；RocketMQ 事务 `afterCommit` 异步推送订单播报与单条商品增量向量同步。
- **工程化门禁与可观测**：Langfuse 全链路跨语言 Trace + Prometheus `/metrics` 运行时监控 + GitHub Actions 双语言自动化 CI。

---

## 3. 实测性能与评测数据

### 3.1 Java 业务层并发压测（Phase 2 · 510 商品 / 504 订单，50 并发 `ab`）

| 压测接口 | QPS | P50 延迟 | P99 延迟 | 缓存命中 / 错误率 |
|---|---:|---:|---:|---|
| 热缓存商品详情 `GET /api/products/1001` | **3,410.58** | 13 ms | **30 ms** | 100% 命中 / **0 5xx** |
| 商品分类分页直查（MySQL 复合索引） | 747.52 | - | 172 ms | **0 5xx** |
| 订单状态分页直查（MySQL 复合索引） | 1,020.64 | - | 115 ms | **0 5xx** |
| ZSET + Lua 滑动窗口限流（120次/60s） | - | - | - | 200 请求精确放行 **120** / 429 拒绝 **80** |

### 3.2 RAG 检索消融对比（Phase 4 · 57 题：42 规则 + 15 语义导购）

| 检索模式 | Top-1 命中率 | Top-3 命中率 | MRR@3 | 单次平均耗时 |
|---|---:|---:|---:|---:|
| 纯关键词（BM25） | 54/57 (94.7%) | 55/57 (96.5%) | 0.956 | 11.7 ms |
| 纯向量（BGE-M3） | 56/57 (98.2%) | 57/57 (100.0%) | 0.991 | 104.5 ms |
| **混合检索（向量 + BM25 + RRF）** | **57/57 (100.0%)** | **57/57 (100.0%)** | **1.000** | **68.3 ms** |

### 3.3 全量 100 题端到端与 LLM-as-Judge 评测（[report_v1.md](file:///Users/guoke/IdeaProjects/shop-copilot/agent-runtime/evals/report_v1.md)）

| 指标 | 实测结果 |
|---|---|
| 100 题端到端综合通过率 | **95 / 100 (95.0%)**（平均耗时 `3.16s`） |
| 意图路由准确率 / 工具调用准确率 | **97.0%** / **96.0%** |
| 模糊送礼与场景语义导购 | **15 / 15 (100.0%)** |
| 规则问答引用溯源率 | **40 / 42 (95.2%)** |
| **LLM-as-Judge 忠实度 / 幻觉率**（57 题规则+库外防幻觉） | **57 / 57 (100.0%)** / **0.0%** |

---

## 4. 一键全栈部署（新机器 30 分钟内跑通）

### 前置依赖
- Docker & Docker Compose
- 本机安装 [Ollama](https://ollama.com/) 并拉取向量模型：`ollama pull bge-m3`
- 准备一个 DeepSeek API Key（或兼容 OpenAI 协议的模型 Key）

### 第 1 步：配置环境变量
```bash
cp infra/.env.example infra/.env
# 编辑 infra/.env，填入 MYSQL_ROOT_PASSWORD、PG_PASSWORD 与 DEEPSEEK_API_KEY
```

### 第 2 步：一键构建并启动全栈 8 容器
```bash
docker compose --env-file infra/.env -f infra/docker-compose.yml up -d --build
```
包含：`sc-mysql`、`sc-redis`、`sc-pg`、`sc-mq-namesrv`、`sc-mq-broker`、`sc-business-api`（`:8080`）、`sc-agent-runtime`（`:8000`）、`sc-frontend`（`:3000`）。

### 第 3 步：一键初始化数据库与向量知识库
```bash
./infra/scripts/init_all.sh
```
脚本会自动幂等建表、灌入最小种子数据、执行数据库结构校验，并完成 24 篇规则文档与在售商品的向量化入库。

### 第 4 步：打开浏览器体验
- **买家端智能客服（Vue 3）**：`http://localhost:3000`
- **Java OpenAPI / Swagger**：`http://localhost:8080/swagger-ui.html`
- **运维健康指标（JSON / Prometheus）**：`http://localhost:8000/api/metrics` · `http://localhost:8000/metrics`

---

## 5. 本地开发模式（前后端热重载调试）

```bash
# 1. 仅启动基础设施容器
docker compose --env-file infra/.env -f infra/docker-compose.yml up -d mysql redis postgres rocketmq-namesrv rocketmq-broker

# 2. 启动 Java（终端 1）
source env.sh && set -a && source infra/.env && set +a
(cd business-api && mvn spring-boot:run)

# 3. 启动 Python（终端 2）
(cd agent-runtime && uv run uvicorn app.main:app --reload --port 8000)

# 4. 启动 Vue 3（终端 3，访问 http://127.0.0.1:5173）
(cd frontend && npm install && npm run dev)
```

---

## 6. 目录结构

```text
shop-copilot/
├── business-api/     # Java 17 Spring Boot 3 + MyBatis-Plus + Spring AI MCP Server + RocketMQ
├── agent-runtime/    # Python 3.13 FastAPI + LangGraph + Hybrid RAG + Guardrails + Evals
├── frontend/         # Vue 3 + TypeScript + Vite 买家客服工作台（Nginx 托管）
├── infra/            # Docker Compose、MySQL/PG DDL、压测脚本与一键初始化脚本
└── docs/             # 阶段开发计划与面试题库沉淀
```
