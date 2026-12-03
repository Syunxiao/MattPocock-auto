# 开发技能集 + Auto Development

本项目完整收录 [Matt Pocock 的技能库](https://github.com/mattpocock/skills/tree/fe3b143d813e0d9f0b22531e4e4c5f239745d643)，并新增一个明确调用的 `auto-development` 自动开发入口。40 个原技能的名称、附属文件、调用权限和独立行为保留。新增能力包括持久化协调、真实验证证据和中断恢复；项目独立维护，不代表 Matt Pocock 官方或其背书。

[English](README.md) · [全部 41 个技能](docs/commands.md) · [宿主验证记录](docs/host-smoke-matrix.md)

## 第一次使用

[直接下载 Preview ZIP](https://github.com/Syunxiao/MattPocock-auto/releases/download/v0.2.0-preview.3/auto-development.zip) · [SHA-256 校验文件](https://github.com/Syunxiao/MattPocock-auto/releases/download/v0.2.0-preview.3/SHA256SUMS) · [五分钟上手](docs/quickstart.zh-CN.md)

从 [Releases](https://github.com/Syunxiao/MattPocock-auto/releases) 下载版本对应的 `auto-development.zip`，完整解压，在包含 `package.json` 的目录执行：

```sh
node scripts/cli.mjs setup --lang zh
```

引导会检查环境，让你选择目标目录、实际使用的客户端和技能集合，再预览安装内容。默认推荐 standard；full 仍保留全部 41 个技能。安装完成后会给出进入项目和调用技能的步骤。

想先试一遍功能改造：

```sh
node scripts/cli.mjs setup --demo --lang zh
```

按 [五分钟上手](docs/quickstart.zh-CN.md)创建独立练习目录，体验“JSON 验收失败 → Agent 实现 → 测试通过 → 独立审查”。准备环境需要 Node.js 20+、Python 3.10+、Git，以及已登录的 Claude Code 或 Codex。安装器不会修改全局权限；客户端的正常项目信任、命令权限和 hooks 信任仍需检查。

## 安装到新项目或已有项目

自动开发要求 Node.js **20+**、Python **3.10+**、Git，以及允许执行项目 Node/Python/Git 命令和专家任务的可信编码 Agent 会话。模板没有 npm 运行时依赖。个别上游技能还需要 Bash、tracker CLI、Claude CLI 或目标项目工具，详见命令清单。

需要非交互安装时，在完整解压目录执行：

源码位于 [Syunxiao/MattPocock-auto](https://github.com/Syunxiao/MattPocock-auto)，可通过 **Code → Download ZIP** 下载或克隆。需要固定版本与校验文件时，使用 Preview Release 附带的 ZIP 和 SHA256SUMS。

```sh
node scripts/install.mjs --target ../my-project --host both --preset full --preview
node scripts/install.mjs --target ../my-project --host both --preset full
node scripts/doctor.mjs --target ../my-project
```

默认 full：40 个上游技能加 auto-development。standard：上游官方插件的 27 个稳定入口加 auto-development，共 28 个：

```sh
node scripts/install.mjs --target ../my-project --host claude --preset standard
```

安装后的支持文件统一放在 `.auto-development/toolkit/`。项目根目录不会再新增 `workflow/`、`scripts/`、`adapters/`、`config/`、`vendor/` 等源码目录，只保留客户端发现技能和专家所需文件、hooks/说明配置及运行数据目录。

宿主可选 claude、codex、both。安装器保护已有自定义技能和说明文件，用托管区块合并指令、按事件和 matcher 去重合并 Claude hooks，并忽略目标项目运行数据。遇到冲突需合并用户修改，不会覆盖。同一宿主可分别选择 standard/full；选择性卸载会保留另一宿主。

完整自动开发请使用项目安装器。插件方式当前提供技能集和专家定义预览，不会自动把 workflow、scripts 等运行文件部署到目标项目；使用自动入口前仍需项目安装。每个宿主避免同时启用插件与同名复制技能，原 Matt 插件与本分发并装也会重复。

可使用 `node scripts/cli.mjs install ...`、`doctor ...`、`list`。package 声明了 auto-development 可执行入口；当前没有宣称已发布 npm 包。

## 原有技能与自动开发

[清单](docs/commands.md)包含 engineering、productivity、实验和 misc 的所有技能。Claude Code 使用技能命令或选择器；Codex 可明确选择 `$implement-spec`、`$auto-development` 等技能。插件可能添加命名空间，以宿主实际显示名称为准。安装完成后重新打开 Agent 会话，让宿主重新发现技能。

原有命令独立使用：grill-with-docs 负责访谈，to-spec 整理规格，to-tickets 建立依赖任务图，implement-spec 保留 worktree 和并发实现方式。code-review 独立审查 Standards 与 Spec。setup-matt-pocock-skills 保留原配置交互。实验技能仍标实验；misc 保留上游不维护的状态。

需要完整自动流程时明确调用 **auto-development**：

> 为 CLI 增加 --json，保持文本输出兼容，补充行为测试。

它检查已有修改与配置、完成必要澄清、生成本地规格和纵向任务图、按公共边界 TDD 实现、运行真实验证、独立审查需求与规范，并按发现返工。只有这个自动入口采用串行实现专家；其他原技能不受此限制。tracker 与提交/PR 策略确定一次后复用；创建外部 issue、推送和发布遵守用户授权。

仅用户调用的上游技能不会被另一个技能直接调用。自动入口使用 grilling、domain-modeling、tdd、codebase-design 等模型可调用技能及本项目[内部流程](workflow/procedures/orchestration.md)，不靠删除调用权限来串命令。不提交代码的任务使用内部工作区差异审查流程，保留上游 code-review 对已提交差异的原行为。

## 配置目标项目验证

安装器不覆盖目标项目验证配置。自动开发前，在 verification-profile.json 中填写真实存在的命令：

```json
{
  "version": 1,
  "checks": [
    {"id": "unit-tests", "name": "Unit tests", "program": "python", "args": ["-m", "unittest", "discover", "-s", "tests"]}
  ]
}
```

```sh
node workflow/runner/verify.mjs --profile verification-profile.json --out .auto-development/verification/run-001.json
```

不强制数据库、浏览器、npm、构建或框架。缺少必需工具、输入或检查不能算通过；空配置不能代替验收覆盖。[Node](examples/node-cli/) 和 [Python](examples/python-cli/) 示例提供可执行配置。根配置用于验证模板自身，不能原样用于无关项目。

## 继续、诊断与迁移

对 auto-development 说“继续当前任务”，它会读取持久状态，不另开重复任务。只读查看：

```sh
python workflow/core/workflow-coordinator.py --status --json
python workflow/core/workflow-recovery.py --inspect --json
```

状态只由 coordinator 写，证据只由 runner 生成。执行其授权的 begin、validate、commit 和 recovery 命令。确认旧执行退出后才能接管，并保留失败记录。完成要求所有验收证据和 `--check-state --deep --json` 都通过，不能只看进程退出码。

状态、租约、日志、安装所有权和证据位于忽略的 `.auto-development/`。旧已完成运行记录可按原始字节归档：

```sh
node scripts/migrate-runtime.mjs --from ../historical-runtime --target ../my-project --preview
node scripts/migrate-runtime.mjs --from ../historical-runtime --target ../my-project
```

迁移保留原字节和哈希，不改历史状态或证据；活动任务会拒绝归档。归档属于私有运行数据，不进入发布包。

## 更新与卸载

```sh
node scripts/install.mjs --target ../my-project --host both --preset full --preview
node scripts/install.mjs --target ../my-project --host both --preset full --update
node scripts/install.mjs --target ../my-project --host both --uninstall --preview
node scripts/install.mjs --target ../my-project --host both --uninstall
```

修改过的受管文件会保护；同名非受管文件会报冲突。卸载只删除安装器创建且未改动的文件及对应 hooks、托管块，保留无关设置和用户定制技能。

## 宿主支持与验证边界

自动检查覆盖生成入口、调用权限、完整资源复制、adapter fixtures 和真实 coordinator 子进程恢复；这些不能证明原生客户端事件送达。[宿主记录](docs/host-smoke-matrix.md)单独记录实际运行、完整流程和恢复结果；支持范围以该记录为准。未测试的版本仍未验证，CLI 测试不代表桌面端或 IDE 通过，不虚构 close/release API。

原生 hooks 从活动 coordinator 租约和本次执行身份读取上下文；没有授权的自动开发任务或属于其他技能的事件直接跳过。项目安装器将 Claude hooks 合并到 `.claude/settings.json`，将 Codex hooks 合并到 `.codex/hooks.json`，保留已有无关条目。通过客户端正常界面检查并信任项目 hooks；安装不会自动授予信任或修改全局权限。编排器仍可通过明确的 recovery CLI 记录生命周期。插件 manifest 提供技能与专家定义，不宣称插件会自动启用 hooks 或部署项目运行文件。

## 来源、许可与发布

上游原件位于 vendor/mattpocock-skills/；本地扩展位于 skills/auto-development/ 与 workflow/。config/skills-registry.json 驱动生成和安装；上游固定完整 commit，并逐文件校验哈希。不要手改 vendor 或生成副本。

```sh
node scripts/sync-upstream.mjs --check
node scripts/check-skills.mjs
node adapters/generate.mjs --check
```

更新上游必须明确选择经审阅的 commit。`.claude-plugin/` 提供本项目身份的插件及 marketplace 定义，包含完整技能集；没有执行 marketplace 发布。完整自动开发以项目安装器为准。

[贡献指南](CONTRIBUTING.md)、[许可证](LICENSE)、[第三方声明](THIRD_PARTY_NOTICES.md)保留来源和再分发要求，包括上游许可及嵌套 credits。当前已再分发上游技能原文件和资源。

公开仓库已采用新的 Git 历史，发布检查分别审计当前源码与现有历史；本机运行记录和备份不进入发行包。原生宿主完整流程与恢复实测充分前，版本保持 preview，支持范围以宿主验证记录为准。
