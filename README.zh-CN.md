# ToolScope Audit：从调用轨迹审查 Agent 工具权限

对照本地的 MCP 工具目录、批准清单和 OpenTelemetry 轨迹，找出已观察到但未获批准的工具执行，以及已暴露但样本内未观察到的工具。程序不联网、不调用工具，也不修改权限。

[English](README.md)

[目录](examples/catalog.json) · [授权](examples/policy.json) · [轨迹](examples/trace.json) · [审计测试](tests/test_audit.py)

## 适用场景

可以在 Agent 评估结束后的 CI、扩大工具授权前的审查，以及需要复现 MCP 调用清单的事件复盘中运行 ToolScope Audit。一个轨迹文件可包含多个 OTLP resource 和 instrumentation scope 分组；程序会合并其中的 span，并按 trace ID 与 span ID 去重重复导出。

Python 3.10+，无第三方依赖。在仓库目录运行：

```sh
python toolscope_audit.py --catalog examples/catalog.json --trace examples/trace.json --policy examples/policy.json
```

示例故意返回 `1`：`documents/read` 已获批准，`tickets/read` 没有。工具同名并不代表授权相同。`documents/search` 没出现在样本里，只列为人工审查项。

## 把结果放进评审记录

```sh
python toolscope_audit.py --catalog examples/catalog.json --trace examples/trace.json --policy examples/policy.json --format markdown
```

示例返回 `1`。报告把实际发生的未授权调用 `tickets/read` 和目录中开放但未观察到调用的 `documents/search` 分开列出，同一个工具可出现在多张表中。再加 `--min-tool-spans 3`，两条调用不足三条，程序返回 `2`，仍会列出已观察到的未授权调用。报告中保留了服务和工具名称，分享前请检查这些标识符。

## 在持续集成中使用

在 CI 中可以追加 `--expect-scope support-triage-demo`，把示例命令固定到 policy 中精确记录的授权范围。程序会在处理轨迹前，将该值与 policy 的 `scope` 精确比较；不相等时返回 `2` 且不输出报告。这个检查能发现选错 policy 文件，但不能证明轨迹在现实中确实来自该范围。

例如，一次回归计划至少采集 100 次工具执行，可加 `--min-tool-spans 100`。只统计去重后能确定服务器和工具名的执行。数量不足时返回 2，同时保留已发现的违规项。样本数量不能代表对所有场景的覆盖程度。

如果一次评估跨了两个日志文件，同一份授权清单下可以重复传入 `--trace`。例如在命令中使用 `--trace first.json --trace second.json`。请先导出已停止写入的日志。指向同一文件的多个路径（包括硬链接）会虚增 `inputSpans`，程序会拒绝读取。读取期间发生日志轮转或内容变动，程序也会停止。程序逐份读取，`inputSpans` 保留原始总数，`uniqueToolSpans` 会跨文件去重。同一对 trace ID 和 span ID 的工具归属冲突时，程序返回 `2`，不输出部分报告。

仓库还放置了第二份轨迹导出，其中有一条重复 span 和一条新的已批准调用。可直接复现轮转去重：

```sh
python toolscope_audit.py --catalog examples/catalog.json --policy examples/policy.json --expect-scope support-triage-demo --trace examples/trace.json --trace examples/trace-continued.json
```

原有 `tickets/read` 仍未获批准，因此命令返回 `1`。实测证据为 `inputSpans: 4`、`uniqueToolSpans: 3`、`unattributedToolSpans: 0`，`documents/read` 的 `spans` 为 `2`：重复导出已去除，新 span 仍保留。测试会执行这条精确命令并核对报告。

目录需提供每台服务器完整、未分页的 `tools/list` 响应；轨迹使用 OTLP JSON。每个输入文件最多 32 MiB，一次运行的全部轨迹合计最多 100,000 个 span。对 MCP 工具执行 span，采集端必须显式写入自定义属性 `toolscope.audit.server_id`，其值与目录里的服务器 ID 完全一致。工具名来自 `gen_ai.tool.name`，操作由 `mcp.method.name` 或 `gen_ai.operation.name` 标识。请确保所有输入属于同一工作流、环境和授权身份；工具不会猜测或验证它们在现实中是否同源。[精确输入契约](README.md#prepare-the-three-inputs)

- `0`：给定样本未观察到不符合批准清单的执行。
- `1`：观察到至少一项未获批准的执行。
- `2`：输入不合法或证据不足；证据不足时仍输出已知发现，不把缺失当成通过。

报告不复制工具参数、结果和原始 span，但标识符仍应视情况脱敏。历史样本不能证明完整权限需求，故不应据此自动撤权。运行 `python -B -m unittest discover -s tests -v` 验证。另见 [英文文档](README.md) 和 [MIT 许可证](LICENSE)。


---

[全部项目](https://github.com/7w0nder5)　·　[持续集成](https://github.com/7w0nder5/011-toolscope-audit/actions)
