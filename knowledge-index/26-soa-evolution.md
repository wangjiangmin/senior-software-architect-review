# 知识点 26 · SOA 与架构演化

## 一、核心概念

### SOA 核心思想与设计原则

核心：**以服务为基本单元**，通过**松耦合、可复用**的服务组合业务流程。

教科书八原则：**服务复用、服务契约、松耦合、服务抽象、服务自治、服务无状态、服务可发现、服务可组合**。

> "服务无状态"指服务实例不保存会话状态，状态外置（数据库/缓存），以便水平扩展与故障转移。

### Web Service 三要素

**SOAP**（消息协议）/ **WSDL**（服务描述）/ **UDDI**（注册与发现）。

- **WSDL** 描述服务的接口、操作、消息格式与访问地址，是"服务契约"的载体。

### 编排 vs 编制

| 维度 | **编排 Orchestration** | **编制/协同 Choreography** |
|---|---|---|
| 控制方式 | **中央引擎**集中指挥（如 BPEL 引擎） | **去中心化**，各方靠消息/事件约定协作 |
| 可追溯性 | 单一控制视角，流程实例全程可见 | 需拼接事件日志，追溯弱 |
| 适用 | 企业内跨部门流程 | 跨企业 B2B 场景 |

- **BPEL**：业务流程执行语言，用于**编排**流程的描述与执行。

### SOA / 微服务 / 单体 对比

| 维度 | 单体 | SOA | 微服务 |
|---|---|---|---|
| 粒度 | 一个部署单元 | 粗粒度服务（可含多模块） | 细粒度、按业务能力拆分 |
| 通信 | 进程内调用 | ESB / Web Service（偏重） | 轻量 HTTP/RPC + 消息 |
| 数据 | 单库 | 可共享库/总线 | **每服务独立库**（去中心化） |
| 治理 | 弱 | 中心化治理（ESB/注册中心） | 去中心化治理 + 平台化 |
| 部署 | 整体 | 整体/部分 | 独立部署 |

### 架构演化模式

| 模式 | 思想 |
|---|---|
| **绞杀者 Strangler Fig** | 新功能用新服务实现，**门面路由**逐步把旧功能迁走，旧系统慢慢"萎缩" |
| **防腐层 ACL** | 在新旧模型间加**转换层**，隔离旧系统脏模型，避免污染新架构 |
| **数据库垂直拆分** | 按业务域拆库，避免跨库 JOIN，跨库一致性用**分布式事务/最终一致** |

### 上云 6R

**Rehost**（原样搬迁 lift-and-shift）/ **Replatform**（小改上云，如换托管 RDS/MQ）/ **Repurchase**（换 SaaS）/ **Refactor/Re-architect**（重构云原生）/ **Retire**（淘汰）/ **Retain**（暂时保留）。

> Rehost 改动最小、见效最快，但不享受云原生红利。

### 演化原则

业务价值驱动、**渐进式**小步演进、**可回滚**、灰度验证、以度量（可用性/成本/交付效率）判断是否继续。

## 二、关联资源

- 选择题库：[exam-bank/26-soa-evolution.md](../exam-bank/26-soa-evolution.md)（20 题，含八原则、编排/编制、三方对比、绞杀者、ACL、6R）
- 案例题型：[past-papers/case-types/10-soa-integration.md](../past-papers/case-types/10-soa-integration.md)、[past-papers/case-types/11-architecture-evolution.md](../past-papers/case-types/11-architecture-evolution.md)
- 相关知识点：[knowledge-index/15-microservice-cloud-native.md](./15-microservice-cloud-native.md)、[knowledge-index/25-enterprise-integration.md](./25-enterprise-integration.md)
- 论文提纲：[past-papers/paper-topics/07-soa.md](../past-papers/paper-topics/07-soa.md)、[past-papers/paper-topics/09-architecture-evolution.md](../past-papers/paper-topics/09-architecture-evolution.md)

## 三、典型例题

### 📚 选择题 1（编排 vs 编制，题库第 7 题）

关于服务编排（Orchestration）与服务编制/协同（Choreography），下列描述正确的是：
- **A. 编排由中央引擎集中指挥各服务（如 BPEL 引擎），编制是去中心化的、各方靠消息/事件约定自行协作**
- B. 二者完全等价，只是叫法不同
- C. 编排没有中央控制者，编制有中央控制者
- D. 编制的流程可追溯性强于编排

**答案**：A

### 📚 选择题 2（6R 之 Rehost，题库第 16 题）

上云策略 6R 框架中，"Rehost"指的是：
- **A. 搬迁（lift-and-shift），原样迁移到云上虚拟机，改动最小、见效最快，但不享受云原生红利**
- B. 重构为云原生微服务 + 容器 + Serverless
- C. 用 SaaS 产品替换自建系统
- D. 评估后直接淘汰下线

**答案**：A

### 🎯 案例填空：遗留系统演化

| 情形 | 策略 |
|---|---|
| 核心业务、技术老旧 | 改造：绞杀者逐步替换 + ACL 隔离 |
| 非核心、价值低 | 淘汰或维持封装 |
| 需快速上云、预算紧 | 先 Rehost，再 Replatform |

### ✍️ 论文场景

"对运行 12 年的核心系统采用**绞杀者模式**演进：以**防腐层**隔离旧模型，按业务域分 8 批迁移；每批灰度 5% 流量验证后全量，18 个月完成替换，期间业务零中断。"