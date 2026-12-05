---
name: code-companion
description: >-
  为 git diff、commit 或 GitHub PR 中的改动代码文件生成「行号对齐的中文伴随解释文件」（同代码后缀）
  及三栏对齐（Before | After | Companion）HTML 对比视图。当用户要求快速看懂 PR/commit/diff 的功能、逻辑结构和实现细节，
  或需要生成代码伴随解释文件与三栏 diff 阅读器时使用。
---

# Code Companion（代码伴随文件生成与三栏对齐 Diff）

本 Skill 采用「**确定性脚本锁定结构 + Agent 按槽位撰写中文解释 + 自动不变量校验 + 三栏对齐阅读器**」流水线，保证 Companion 与 After 在行号、导入、未改动行及类/方法/函数定义上 100% 严格对齐。

## 变换铁律（由脚本强制保证与校验）

1. **后缀不变**：伴随文件 `C/<relpath>` 保持与原代码文件完全一致的后缀名。
2. **导入与导出声明不变**：`import` / `from ... import` / `if TYPE_CHECKING:` / `__all__ = [...]` / `#include` / `using` / `use` 等模块导入与导出声明保持与 After 逐字一致。
3. **未改动不变（整条语句除外）**：diff 中未改动（`equal`）行保持与 After 逐字一致；但若某条未改动行与改动行属于同一条多行语句（跨行赋值、推导式、函数调用、字面量等），整条语句一并纳入解释槽位，不允许出现「一半注释、一半原始代码」的切断效果。
4. **结构定义不变且行号对齐**：改动区域内的类、方法、函数、装饰器、定义声明行保持与 After 逐字一致，且行号严格 1:1 对齐。
5. **功能代码替换为中文文字解释**：改动区域内其余功能代码段（槽位 `S1, S2, ...`）按行号预算替换为目标语言注释格式的中文文字解释。

## 「代码文字解释」写作规范（介于伪代码与注释之间）

写每个槽位的中文解释时，必须同时满足三项要求：
1. **解释定位与作用**：在函数/类的第一个槽位先点明该函数/类承担的职责；对每个逻辑段说明它在实现所属函数/类目标时起什么作用。
2. **保留实现方法与关键细节**：不能只写笼统结论（如“校验参数”），要说清**具体怎么实现**（用了什么数据结构、调用了什么关键 API、遍历了什么维度、边界分支如何处理、为什么这样设计）。
3. **按行锚定、反映控制流缩进**：
   - 将每个槽位写成 `{"line_no": "中文解释"}` 映射，让每条解释严格对齐 After 中对应代码行。
   - **禁止在单条解释内插入换行符**（长解释保持为单行，由三栏阅读器的软换行同步撑开行高）。
   - 保留对应行的原始缩进（脚本默认继承 After 中对应行的缩进），让 `if`/`for`/`with`/`try` 的嵌套结构一眼可见。
   - **一条多行语句只写一条完整解释**：跨行赋值、推导式、函数调用、元组/字典字面量等，整条语句只写一条中文解释，写在该语句的**首行**；该语句其余物理行一律留空字符串 `""`。禁止把同一条语句拆成多行解释（`verify` 会对续行有文字直接报错）。槽位内若包含多条独立语句，则每条语句各自在自己的首行写一条完整解释。
   - 若 `a_removed` 非空（即该处替换或删除了旧逻辑），顺带点出「相比旧版改为……」，帮阅读者秒懂变更意图。

### 正反例对照

- **反例（太像普通注释，丢失实现细节）**：
  `# 做梯度规约并恢复精度`
- **反例（太像直接翻译语法的伪代码，丢失业务目的）**：
  `# 如果 env.world_size > 1，循环 group in mesh.get_all_groups()，调 all_reduce`
- **正例（目标粒度：目的 + 实现方式 + 控制流结构 + 关键标识符）**：
  - `L45`: `若处于多卡分布式环境（world_size > 1），将本地统计张量沿数据并行组全局求和：`
  - `L46`: `获取 dp_sync_mesh，它同时覆盖 1D DP 和 2D HSDP 的复制/分片同步维度`
  - `L47`: `逐个遍历该网格下的全部底层通信进程组（确保 2D HSDP 两维都归约到位）`
  - `L48`: `调用 dist.all_reduce(..., SUM) 原地汇总所有 rank 的局部和，得到全局一致的统计量`

- **反例（把一条多行定义拆成多行解释）**：`L186` 写「生成内层分片同步维度元组」，`L187` 再写「遍历候选轴」，`L188` 写「结束」——同一条语句被切成几段，阅读成本反而更高。
- **正例（整条语句一条完整解释，其余行留空）**：
  - `L186`: `生成内层分片同步维度元组 shard_sync_dims：遍历 ("dp", dp_size)、("cp", cp_size)、("sp", sp_size) 候选轴，仅保留 dp 或 size>1 的活跃轴，供后续与 dp_replicate 拼接；`
  - `L187`: `""`
  - `L188`: `""`

## 标准执行流程

脚本位于本 Skill 目录下的 `scripts/companion.py`：

### 1. 提取 Before / After 并切分 AST 锁定槽位

```bash
# GitHub PR 或远端 Commit（支持 --files 过滤特定文件或 glob）
python scripts/companion.py extract --pr 42 --repo owner/repo --out <work_dir> [--files path1 path2 ...]
python scripts/companion.py extract --commit <sha> --repo owner/repo --out <work_dir> [--files ...]

# 本地 commit / commit range / 工作区 diff
python scripts/companion.py extract --commit HEAD --cwd <repo_dir> --out <work_dir>
python scripts/companion.py extract --range main...HEAD --cwd <repo_dir> --out <work_dir>
python scripts/companion.py extract --working-tree [--staged] --cwd <repo_dir> --out <work_dir>
```

输出：
- `<work_dir>/A/<relpath>`、`<work_dir>/B/<relpath>`（脚本内部保存 Before 与 After 的固定目录）
- `<work_dir>/manifest.json`
- `<work_dir>/tasks/<slug>.slots.json`（每个槽位包含行号范围、行数预算、所属类/函数签名、`logical_statements` 语句跨度、旧版 `a_removed` 及逐行代码）

### 2. Agent 读取槽位文件并写出解释 JSON

逐个读取 `tasks/<slug>.slots.json`，写出 `explanations/<slug>.json`：

```json
{
  "path": "path/to/file.py",
  "file_summary": "一句话概括本文件在本次变更中的职责与核心改动",
  "slots": {
    "S1": {
      "lines": {
        "12": "多行语句首行的完整解释（无需手写注释符 #，脚本自动按原缩进和注释符格式化）",
        "13": "",
        "14": "下一条独立语句的完整解释"
      }
    }
  }
}
```

### 3. 拼装伴随文件 `C/<relpath>` 并执行硬校验

```bash
python scripts/companion.py assemble --dir <work_dir>
python scripts/companion.py verify --dir <work_dir>
```

校验不通过（行数偏移、锁定行被改动、槽位未加注释）必须修正后重跑，直到 `verify` 全绿通过。

### 4. 渲染三栏对齐视图（Orca 插件 `.companion.json` + HTML）

```bash
# 同时输出 Orca 主区插件包 (*.companion.json)、独立 HTML 与可选内联视图
python scripts/companion.py render --dir <work_dir> \
  --bundle-out <work_dir>/review.companion.json \
  --out <work_dir>/viewer.html \
  [--inline-out "$ORCA_CHAT_SCRATCH_DIR/companion-pr42.html"]

# 若已安装启用 local.code-companion-viewer 插件，可直接在 Orca 主区开宽屏 Tab 查看
orca plugin open local.code-companion-viewer --editor <work_dir>/review.companion.json
```

### 5. 投递到目标开发工作区（便于同屏追问开发 Agent）

用户通常会在开发工作区里**一边看三栏视图，一边向开发 Agent 提问**（开发 Agent 无需知晓本 Skill）：

1. 使用 `deliver` 子命令将 `xxx.companion.json` 投递到目标开发工作区的 `.companion/` 目录（自动写入 `git rev-parse --git-path info/exclude`，兼容普通仓库与 git worktree，绝不修改共享 `.gitignore`，确保 `git status` 干净）：
   ```bash
   # 本地工作区
   python scripts/companion.py deliver --bundle <work_dir>/review.companion.json --worktree-path <local_worktree>
   # 远程 SSH 工作区
   python scripts/companion.py deliver --bundle <work_dir>/review.companion.json --worktree-path <remote_worktree> --ssh <ssh_host>
   ```
2. 本地工作区可直接运行 `orca plugin open local.code-companion-viewer --editor <worktree>/.companion/xxx.companion.json`；远程工作区投递完成后提示用户在工作区文件树中点击 `.companion/xxx.companion.json` 打开（后续重复覆盖同一文件时，已打开的 Tab 会自动热刷新）。

- 三栏模式：`Before | After | Companion`（自动在删除处对齐空槽、软换行时三栏同步撑开行高）。
- 支持一键切换 `After | Companion` 或 `Before | After`，以及折叠未改动代码、跳转类/函数定义、上一/下一改动跳转、关键词搜索（输入即自动滚动到首个命中，`Enter` / `Shift+Enter` 依次跳转）与校验状态展示。
