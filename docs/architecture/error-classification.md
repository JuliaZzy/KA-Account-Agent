# 原始错误识别与补偿策略

本文描述当前实现。运行、投递与清扫流程见 [errors.md](errors.md)，不变量见 [I-4](../INVARIANTS.md#i-4-错误分类只有一个函数)。

## 一份原始异常，两张表

已有异常直接向上传递，保留对象身份、类型、消息、异常链和 traceback。外部边界调用 `observe_error` 附加 boundary、provider、model、operation，不生成新的异常。

- `backend/resilience/registry.py`：识别表，回答“这是什么错误”。
- `backend/resilience/policy.py`：策略表，回答“要不要重试、换模型、计入熔断”。
- `backend/resilience/errors.py`：统一 `classify` 与 `to_error_json`，不执行补偿。

本系统主动产生的领域错误（预算耗尽、配置缺失、质量门失败）仍使用明确的领域异常。它们有自己的业务含义，不用于替换已有 SDK/HTTP 异常。

## 识别规则

注册表先匹配人工登记的完整异常类型、边界和可选 operation，然后应用公共协议规则：

- 外部 HTTP：429 限流、408 超时、402 账户额度、5xx 服务错误、401/403 认证、其余 4xx 参数错误；响应体内厂商码只记录，不猜测其含义。
- 外部传输：真实的 httpx/OpenAI/标准库超时与连接异常；类型使用完整类或 MRO，不按短类名和报错字符串猜测。
- MCP JSON-RPC：-32000 断连、-32001 超时、-32600/-32601/-32602 参数错误、-32603 服务错误、-32700 响应错误，其余整数码为 tool_error。
- OCR、搜索、汇率的 JSON/编码失败属于 bad_response。
- database 边界的 SQLAlchemy/psycopg OperationalError 属于 database。

没有边界的本地 TimeoutError 以及 TypeError、事件循环重入、未知启动失败都保持 unknown，不自动判为网络故障。

## 确认 unknown 后怎样扩展

先从 error_json 的 `exception`（完整限定名）、`boundary`、`operation` 和 `cause_chain` 确认根因。在 registry.RULES 加一项，例如：

```python
ErrorRule(
    exception="vendor.sdk.TemporaryFailure",
    kind="network",
    boundaries=frozenset({"provider"}),
    operation="model.call",
)
```

此后直接复用 network 的重试、路由降级与熔断策略，无须修改工具或 worker。若补偿动作不同，新增一个 kind，并在 POLICIES 配一项；路由是否允许换模型仍由 fallback_on 控制。不要把整个 ValueError 或 Exception 登记为可重试，这会混入本地代码错误。

unknown 默认不重试、不换模型、不计熔断。登记规则只影响后续分类，不自动重跑历史失败；历史记录保留当时的诊断结论。

## 边界与持久化

- 模型客户端：禁止 SDK 隐式重试。模型入口附加 provider 上下文后继续抛出原异常。
- MCP：启动与调用保留原异常，未知异常不会兜底改成 network。
- OCR：HTTPStatusError、ConnectError 等不再转换为 ValueError。
- 翻译：不再捕获所有异常返回字符串，预算、网络与实现错误能到达统一决策。
- 工具执行器：非副作用工具抛出的异常原样传播；已经跨返回值边界的 error_json 使用一个传递载体交给 worker，持久化时返回完整原记录，不覆盖成载体类型。
- 副作用工具：结果不确定时保留完整错误与人工核查标记，不能因为登记可重试就重放外部副作用。

model_calls、tool_calls、agent_runs 通过同一序列化入口保留 kind/code、原类型及模块、来源、HTTP 状态、请求 ID、Retry-After、响应摘要、异常链和脱敏 traceback。响应摘要最多 500 字，traceback 保留末尾 4000 字。脱敏发生在截断前，日志和持久化都不能泄漏密钥。

回归测试见 test_error_registry、test_provider_errors、test_mcp、test_documents 和 test_tool_execution。
