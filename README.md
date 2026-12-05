# code-companion — 代码伴随阅读技能

让 Agent 快速读懂 PR / commit / diff：把改动区域的功能代码替换为**行号严格对齐**的中文文字解释，生成与原文件同后缀的 Companion 文件，并渲染 Before / After / Companion 三栏对齐的对比视图。

## 功能

- **行号严格对齐** — Companion 与 After 在类、方法、函数定义行以及导入、未改动行上逐字一致，行号 1:1 对齐。
- **功能代码转中文解释** — 改动区域的实现代码被替换为「目的 + 实现方式 + 关键细节」的文字说明，介于伪代码与注释之间。
- **整条语句解释** — 多行赋值、推导式、函数调用与字面量按逻辑语句整体纳入解释，只写一条完整说明，避免「一半注释、一半原始代码」的切断效果。
- **自动硬校验** — 脚本强制检查行数偏移、锁定行被改动、槽位未加注释、多行语句续行残留文字，校验不通过时不会产出文件。
- **三栏对比视图** — 支持 `Before | After | Companion`、`After | Companion`、`Before | After` 三种模式，带未改动折叠、符号跳转、hunk 导航与搜索；搜索自动跳到首个命中，`Enter` / `Shift+Enter` 切换命中。
- **多种输入** — 支持 GitHub PR、单个 commit、commit range、本地工作区 diff。
- **投递到开发工作区** — 可把 `.companion.json` 投递到目标工作区 `.companion/` 目录，并自动写入 `.git/info/exclude`，不污染 `git status`。

## 仓库结构

```
code-companion/
├── SKILL.md                     # 技能定义与写作/执行规范
├── scripts/
│   ├── companion.py             # extract / assemble / verify / render / deliver
│   ├── parser_ast.py            # AST 槽位切分与不变量校验
│   └── viewer_template.html     # 三栏对齐阅读器模板
└── README.md
```

## 安装

### 1. 安装技能

把仓库内容复制到 Agent 的技能目录：

```bash
git clone https://github.com/SiweiCui/code-companion-skill.git
mkdir -p ~/.agents/skills/code-companion
cp -r code-companion-skill/SKILL.md code-companion-skill/scripts ~/.agents/skills/code-companion/
```

使用 Claude Code 时也可放到 `~/.claude/skills/code-companion/`。

### 2. 依赖

- Python 3.10+（只用标准库，无需安装第三方包）
- `git`（本地 diff / commit）
- `gh` 已登录（提取 GitHub PR 或远端 commit 时需要）

### 3. 配套阅读器（可选）

三栏视图可以直接看渲染出的 HTML；若使用 Orca，可安装配套插件在 Orca 主区宽屏查看 `.companion.json`：

```text
orca plugin install SiweiCui/orca-code-companion-viewer --json
```

## 使用

技能激活后，直接让 Agent 生成伴随视图即可，例如：

```
生成 PR #42 的 companion
生成 commit 48e476e 的 companion，放到工作区中
```

底层脚本的标准流程：

```bash
# 1. 提取 Before / After 并切分槽位
python scripts/companion.py extract --pr 42 --repo owner/repo --out <work_dir>

# 2. Agent 读取 tasks/*.slots.json，写出 explanations/*.json

# 3. 拼装 Companion 文件并校验
python scripts/companion.py assemble --dir <work_dir>
python scripts/companion.py verify --dir <work_dir>

# 4. 渲染三栏视图（.companion.json / HTML）
python scripts/companion.py render --dir <work_dir> \
  --bundle-out <work_dir>/review.companion.json \
  --out <work_dir>/viewer.html

# 5. （可选）投递到目标开发工作区
python scripts/companion.py deliver --bundle <work_dir>/review.companion.json \
  --worktree-path <local_worktree>
```

## 相关

- 三栏阅读器插件：[SiweiCui/orca-code-companion-viewer](https://github.com/SiweiCui/orca-code-companion-viewer)
- 参考的同风格技能：[SiweiCui/read-pdf-skill](https://github.com/SiweiCui/read-pdf-skill)

## 许可

MIT