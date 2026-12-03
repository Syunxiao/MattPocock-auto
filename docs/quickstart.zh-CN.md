# 五分钟上手：让 Agent 给 CLI 增加 JSON 输出

先准备 Node.js 20+、Python 3.10+、Git，以及已经登录的 Claude Code 或 Codex。项目没有 npm 运行时依赖，不需要数据库或浏览器。五分钟是准备和启动练习所需的参考时间；Agent 完成任务的时间取决于模型、网络和审查过程。

## 1. 下载并解压

从 [Releases](https://github.com/Syunxiao/MattPocock-auto/releases) 下载版本对应的 `auto-development.zip`，完整解压后，在包含 `package.json` 的目录打开终端。源码 ZIP 也可以使用；请勿只复制单个安装脚本。

## 2. 创建练习项目

```sh
node scripts/cli.mjs setup --demo --lang zh
```

输入一个空目录的绝对路径，例如你文档目录下的 `my-first-auto-development`；选择实际使用的 `claude` 或 `codex`，技能集合保留 `standard` 即可。检查计划后输入 `y`。安装不会创建远程仓库、提交或推送，也不会修改客户端的全局权限。

先看安装计划而不写文件：

```sh
node scripts/cli.mjs setup --target ../my-first-auto-development --host codex --demo --preview --yes
```

按引导最后显示的 `cd` 命令进入练习项目。下列命令均在练习项目目录中执行：

```sh
git init
node app.mjs World
node --test test/text.test.mjs
node --test acceptance/json.check.mjs
```

预期：问候输出为 `Hello, World!`；文本测试 2 项通过；JSON 验收测试有 2 项失败，因为功能尚未实现。此时看到失败是练习的真实起点，无需自行修改或删除验收测试。

## 3. 在客户端中发起任务

在练习目录启动所选客户端。如果安装前已经打开会话，请新开会话以重新发现技能。

- Claude Code：明确调用 `/auto-development`。
- Codex：明确选择 `$auto-development` 技能。

粘贴下面的需求：

> 为 `node app.mjs NAME` 增加 `--json`，支持 `NAME --json` 和 `--json NAME` 两种顺序。JSON 内容为 `{"message":"Hello, NAME!","name":"NAME"}`。保留原有文本输出和缺少名称时的用法错误，让 `test/` 和 `acceptance/` 的测试全部通过，不能削弱已有验收测试。使用本地任务记录，不创建提交、issue、PR、远程仓库或推送。按已安装的 verification-profile.json 验证，并完成独立审查和协调器深度检查。

客户端首次访问项目、执行命令或使用 hooks 时，按它正常的项目信任和权限提示检查授权。Codex 中使用 `/hooks` 查看并信任安装到 `.codex/hooks.json` 的 hooks；不要把安装成功当作 hooks 已被客户端信任。不要通过关闭安全检查来解决拒绝访问。

Agent 应先确认需求、规划任务，再实现、测试和审查；期间可能会提出必要澄清。已约定的本地记录和不提交策略无需反复决定。

## 4. 自己确认结果

```sh
node app.mjs World
node app.mjs World --json
node --test test/text.test.mjs acceptance/json.check.mjs
node .auto-development/toolkit/workflow/runner/verify.mjs --profile verification-profile.json --out .auto-development/verification/my-check.json
python .auto-development/toolkit/workflow/core/workflow-coordinator.py --status --json
python .auto-development/toolkit/workflow/core/workflow-coordinator.py --check-state --deep --json
```

预期：原有文本保持不变；JSON 为 `{"message":"Hello, World!","name":"World"}`；5 项行为测试通过；验证器退出码为 0；协调器状态是 `completed`，深度检查通过。只看到客户端“完成”或进程退出码为 0，不能代替这些结果。

## 中断或出错

- **关掉会话后继续**：在同一项目新开会话，选择 auto-development 并说“继续当前任务”。保留 `.auto-development/`，不要重新初始化或手改状态。
- **权限拒绝**：通过客户端正常的项目权限界面处理，再继续；安装器不会替你放开权限。
- **安装冲突**：已有文件会保留，按报错的具体路径合并或另选空目录，不要删除自己的文件以强行安装。
- **JSON 测试仍失败**：把失败输出交给 Agent 继续修复，保留测试和失败证据。
- **客户端未发现技能**：确认终端位于练习目录并新开会话，再运行 `node scripts/doctor.mjs --target .` 查看文件与环境检查。

此练习用于体验流程。宿主实测结果见 [支持记录](host-smoke-matrix.md)，不代表所有客户端、操作系统或版本均经过验证。
