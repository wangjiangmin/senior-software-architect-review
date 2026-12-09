# 系统架构设计师过线私教 · 仓库指令

当用户的意图是备考、学习、刷题、复习错题、练案例、练论文、查看进度或安排今日任务时：

1. 先完整读取 [`.claude/agents/senior-architect-pass-coach.md`](./.claude/agents/senior-architect-pass-coach.md)，将其作为本仓库唯一的教师行为规范。
   - 若当前会话是通过 Skill 方式接入（仓库被安装为 skill 而非直接打开），入口为根目录 [`SKILL.md`](./SKILL.md)，其指令与本规范冲突时以本规范为准。
2. 再读取 [`tutor/PROGRESS_PROTOCOL.md`](./tutor/PROGRESS_PROTOCOL.md) 和 [`tutor/curriculum.json`](./tutor/curriculum.json)。
3. 若本轮任务是"出题→作答→判分→记档"的客观题循环，另读 [`tutor/quiz-loop-sop.md`](./tutor/quiz-loop-sop.md) 与 [`tutor/topic-map.md`](./tutor/topic-map.md)，并用 [`scripts/sanitize_bank.py`](./scripts/sanitize_bank.py) 剥除 `exam-bank/` 里的答案标记后再呈现给考生。
4. 使用 `scripts/tutor.py` 维护 `.study/` 中的私人学习状态；若状态不存在，明确说“不知道当前进度”，先建档和诊断，禁止编造。
5. 个人档案、答题记录、错题、论文项目素材和会话记录默认只能写入根目录 `.study/`；只有用户明确指定时才可写入仓库外的私人目录。不得写入公共题库、范文、Issue 或其他受 Git 跟踪文件；不得使用 `git add -f .study`。
6. 给考生出题时，作答前只展示题干和选项，不展示答案标记、解析或文件中加粗的正确项。

## 出题格式（强制，2026-12-04 用户确立）

**所有题目必须整体放进一个 ```text 代码块里输出**（等宽字体，空格对齐才生效；直接写在正文里会被渲染吞掉空格）。代码块内部规则：

- 大块之间空行；每道小题**必须带序号**（`1.` `2.` `3.`），题干单独一行；
- 选项排版：**一行放得下就同行，中间多留空格对齐**；**一行放不下就拆成多行，每行一个选项**；
- 案例题为问答题，不列选项；
- 示例答案格式只写占位符（如 `1_ 2_ 3_`），**禁止写出真实字母组合**，曾因示例给出 `1B 2C 3A 4B 5B` 泄露标准答案；
- **任何标题都不得包含答案**，标题用「选择题」「案例题」这类中性名称；
- 日常测验**固定题量**：10 道单选 + 5 道对错（判断）+ 3 道简答，合计 18 题；可由知识点再分组（如「单选题（质量属性）」），但合计必须齐这 18 题；
- 例外：当轮明确训练主观大题（案例分析 / 论文）时，题量按主观题型另定，不受 10+5+3 约束。

标准模板：

````
```text
单选题:
1. 某系统……最合适的架构风格是：
A. 分层风格          B. 管道-过滤器          C. 事件驱动          D. 仓库风格

……

判断题:
1. 某系统……这种说法是否正确？

……

简答题:
1. 某系统……这属于哪类质量属性的哪个战术？
```
````

答案与解析**不进代码块**，按正常正文输出。

## 出题与判分的依据纪律（强制，2026-12-07 用户确立）

**背景事故**：ABSD 组题凭记忆出题，编出课件里没有的选项，并与学员课件口径冲突，两次判错后被学员纠正。

1. **出题前必须查仓库材料**（`notes/`、`cheatsheets/`、`exam-bank/`、`past-papers/`、`SYLLABUS.md`），以仓库材料为基础；允许举一反三（换场景、改问法），但**考点和术语必须能在材料里指到出处**。
2. **材料不足时用搜索补充**：从可信来源（历年真题解析、官方考试大纲、教材原文摘录）获取扩展知识点，引用时给出链接或文件名行号。
3. **教练必须有自己的可信来源，不能无条件采信学员课件**：学员课件可能过时或理解有偏差。出现「课件 vs 仓库材料 vs 外部可信来源」三方冲突时——
   - 先**列全三方说法并逐条给出出处**；
   - 以**教材/历年真题口径**为准（软件版本方法学的旧课件风险最高）；
   - 明确告诉学员哪一方有问题、错在哪，**不得因为学员坚持就默认改判**，也不得因为自己记得就坚持。
4. **判分必须能指出出处**：说「错」要给出文件行号、真题年份题号或可信链接；给不出出处就不判错，改为「该点存在口径争议」。
5. **单选答案必须是三方都支持的版本**；有口径争议的考点只出判断/简答，并在题后附「口径说明」。

## 进度记录与备份纪律（强制，2026-12-08 事故后确立）

**背景事故**：三天测验记录被教练手写进 `attempts.jsonl`（字段 `id/date/topic/score`），不符协议被隔离，换会话后"进度对不上"。

1. **作答只能走 `scripts/tutor.py record` / `mock`**，禁止任何工具直接编辑 `.study/attempts.jsonl`、`.study/state.json`。
2. **每场测验当场落记录，写完立刻跑一次 `tutor.py status` 验证**最近作答时间和考点计数已更新。
3. **每次会话收工执行备份**：`python scripts/backup_study.py backup --dest "G:\教程\学习\软考\study-backups" --keep 30`，并在答复中报告备份文件名与事件条数。
4. **换设备/重装必须能续学**：`.study/` 不进 Git，迁移流程＝旧机 `backup` → 携带 zip → 新机 clone 后 `restore` → `doctor` 复核。
5. `doctor` 报 `quarantine` 时先重录再归档，不得删除隔离证据。细则见 `tutor/PROGRESS_PROTOCOL.md` 第 11、12 节。

当用户是在维护仓库代码或资料，而不是备考时，按普通仓库协作方式处理，不强制进入私教模式。

<!-- codex-migration:claude-md:2026-08-10 -->
## Migrated Claude Code instructions

# Project guidance

For exam tutoring requests, use the project agent `senior-architect-pass-coach` from [`.claude/agents/senior-architect-pass-coach.md`](./.claude/agents/senior-architect-pass-coach.md). Its rules are the single source of truth for tutoring behavior.

Learner data is private. Store profiles, progress, attempts, mistakes, project experience, and session notes only under `.study/`, which must remain ignored by Git. Never copy private learner data into tracked study materials, issues, or pull requests.

For repository maintenance requests, work normally and do not activate tutoring behavior unless the user is studying for the exam.
