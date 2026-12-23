# InsightPro ZCode 插件（`v0.7.0`）

[English](./README.md)

零依赖 ZCode 插件，内置 `insightpro` 科研技能、Python 3.9+ 标准库核心 CLI（`insightpro_cli.py`），以及自动发现的 `PostToolUse` 进程级产物校验 Hook。

## 触发方式

直接向 ZCode 提问查询 InsightPro 研究领域/洞察/开放问题/论文、通过 `$insightpro` 手动触发，或发起带文献查新与三层校验的科研构思任务。

## 安装与校验

```bash
zcode plugins marketplace add /absolute/path/to/InsightPro-plugins --scope user
zcode plugins install insightpro@insightpro --scope user
zcode plugins enable insightpro@insightpro --scope user
zcode plugins validate /absolute/path/to/InsightPro-plugins/plugins/zcode/insightpro --json
```

（也可以在 **插件市场 → 新建** 中添加仓库 `https://github.com/liuhanzuo/InsightPro-plugins`。）

## 依赖、权限、网络访问与副作用

- **运行依赖**：仅依赖 Python 3.9+ 标准库（零第三方运行时依赖）。
- **权限**：沿用 ZCode 正常工具/命令权限策略，不声明额外放行权限，也不注册常驻 MCP 服务。
- **网络访问**：仅在用户触发查询/构思时对 `https://insightpro-api.einsia.ai`（无需 API Key）及公开学术索引（arXiv、OpenAlex、Crossref、DataCite、Semantic Scholar）发起只读 HTTPS 请求。
- **本地副作用**：仅在结构化构思任务期间于 `.insightpro/tasks/<task_id>/` 下写入证据账本、Idea Card、评审、校验报告和导出文件。`PostToolUse` Hook 会忽略非 InsightPro 任务工作区的无关文件，且仅在当前任务目录写入 `validation/hook-latest.json`。
