# ToolScope Audit：从调用轨迹审查 Agent 工具权限

对照三份本地文件：MCP 工具目录、批准清单、OpenTelemetry 轨迹。它找出**已观察到但未获批准**的工具执行，以及**已暴露但样本内未观察到**的工具。不联网、不调用工具，也不修改权限。

Python 3.10+，无第三方依赖。在仓库目录运行：

```sh
python toolscope_audit.py --catalog examples/catalog.json --trace examples/trace.json --policy examples/policy.json
```

示例故意返回 `1`：`documents/read` 已获批准，`tickets/read` 没有。工具同名并不代表授权相同。`documents/search` 没出现在样本里，只列为人工审查项。

目录需提供每台服务器完整、未分页的 `tools/list` 响应；轨迹使用 OTLP JSON。对 MCP 工具执行 span，采集端必须显式写入自定义属性 `toolscope.audit.server_id`，其值与目录里的服务器 ID 完全一致。工具名来自 `gen_ai.tool.name`，操作由 `mcp.method.name` 或 `gen_ai.operation.name` 标识。请为同一工作流、环境和授权身份准备这三份数据；工具不会猜测或验证它们在现实中是否同源。[精确输入契约](README.md#prepare-the-three-inputs)

- `0`：给定样本未观察到不符合批准清单的执行。
- `1`：观察到至少一项未获批准的执行。
- `2`：输入不合法或证据不足；证据不足时仍输出已知发现，不把缺失当成通过。

报告不复制工具参数、结果和原始 span，但标识符仍应视情况脱敏。历史样本不能证明完整权限需求，故不应据此自动撤权。运行 `python -B -m unittest discover -s tests -v` 验证。另见 [英文文档](README.md) 和 [MIT 许可证](LICENSE)。
