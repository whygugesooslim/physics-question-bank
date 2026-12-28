# 真实教学任务评测

用匿名的原始需求重跑当前工具，保留首次结果，另请独立评审核对实际教学用途。`tools/eval_teaching_tasks.py` 只读已有 JSON 或 JSONL，不连接题库，不调用模型，不采用或记账。现有组卷规则和发布门槛照常执行。

## 先冻结任务，再看结果

1. 确定完整任务清单，包括不可还原和暂时无法执行的任务。一次交付用一个 `task_id`，同一需求共用 `request_id`，历史同一套题可另给 `sample_id`。同一需求或同一原题单必须在同一组。开发集用于排问题，留出集仅在方案固定后查看。只比较匿名化后可核实的条件，无需重选原卷题号。
2. 重跑仅使用当时已知的范围、用题和作答历史。在隔离环境保存首稿、失败调用、实际缺额与计时。后续修改另开批次。未知历史和无历史需求分别处理。任务与证据只放在私有工作目录，使用代号，去掉姓名、原话、路径和个人记录。
3. 检查人员按已冻结要求核对首稿。盲评只提供匿名目标、可核实的约束和当次卷面及题目材料，隐藏历史评价、参考卷和选题策略。逐题说明直接训练、借用知识、实际负荷、题解是否成立和建议动作。整卷另判教学目标、难度和互补性。结构检查无法替代教学判断。
4. 用完整清单关联结果。漏交和缺证据进入分母，重复记录、外来题号、题序变化、批次错配或材料摘要不符会停止。优先级只统计开发集，同一问题按独立需求数、交付数排序，保留可追溯的任务号。不同问题可能指向同一交付，不能把行数相加当作失败总数。

### 各环节如何衔接

| 环节 | 操作入口和交接 | 可核实的范围 |
|---|---|---|
| 还原需求 | 从授权的原始指令或可核卷单整理 `--tasks` | 记录当时可见证据及推断项。程序不会读取对话或自动恢复历史学情 |
| 重跑出稿 | 隔离副本中用 `query_bank.py` 检索，按任务用 `check_pack.py`、`build_exam.py` 或 `build_lesson.py` 检查与出稿，整理 `--runs` | 一次评测只取同一轮首次结果。把失败也留在清单内，不能用后来的改稿替换 |
| 核对硬条件 | 将锁、检查记录、交付核验和独立复核转换为 `--checks` | 普通版式提醒单列。确认题目无法作答或答案错误时，分别用 `solvability`、`answer_correctness` 记录有据硬错。答案与题序错位另用 `answer_alignment` |
| 独立盲评 | 逐题证据与整卷意见合成 `--reviews`，交给下方汇总命令 | 教学意见按评审来源保存，保留原始档次。确证硬错优先于主观等级，未决疑点保留未核状态，解析跳步等建议单列 |

采集、重跑和评审由对应环节独立完成。工具接收规范化输入，不会自动执行历史重放、阅读页面或复判物理答案。更换轮次需使用新的 `run_id`，保留旧结果，重新核对有序题号及材料摘要后才能汇总。

## 可运行的虚构样例

在项目根目录执行。输出目录必须是新目录。样例只含虚构代号。

```sh
umask 077
work=shards/teaching_demo
mkdir -p "$work"
cat > "$work/input.json" <<'JSON'
{
  "tasks": [
    {"task_id":"T01","request_id":"R01","source":"spec","split":"dev","goal":"虚构专题辨析","difficulty":"中等","count":2,"hard":["scope","history"],"preferences":["light_math"],"family_policy":"prefer_distinct","evidence":"spec_01"}
  ],
  "runs": [
    {"task_id":"T01","run_id":"try01","status":"ok","question_ids":["Q01","Q02"],"seconds":13.5,"evidence":"run_01"}
  ],
  "checks": [
    {"task_id":"T01","run_id":"try01","question_ids":["Q01","Q02"],"checks":[
      {"key":"scope","status":"pass","coverage":"whole","evidence":"scope_01"},
      {"key":"history","status":"pass","coverage":"whole","evidence":"hist_01"},
      {"key":"light_math","status":"unknown"},
      {"key":"family","status":"warn","evidence":"family_01"}
    ]}
  ],
  "reviews": [
    {"task_id":"T01","run_id":"try01","question_ids":["Q01","Q02"],"reviewer_id":"J01","reviewer_type":"codex","blind":true,"grade":"B","goal":"两题切中辨析目标","difficulty":"后题略难","complementarity":"两题角度不同","items":[
      {"question_id":"Q01","action":"keep","evidence":"条件设置适合起步"},
      {"question_id":"Q02","action":"adjust","evidence":"需补一步过渡提示"}
    ],"evidence":"review_01"}
  ]
}
JSON
.venv/bin/python tools/eval_teaching_tasks.py --input "$work/input.json" \
  --expected-count 1 --run-id try01 --out "$work/report"
.venv/bin/python tests/teaching_tasks_regression.py
```

也可分别传入 `--tasks`、`--runs`、`--checks`、`--reviews`，每份为 JSON 数组或逐行一个对象的 JSONL。预检时允许仅传任务。按冻结清单传入 `--expected-count` 核对总数，`--run-id` 限定唯一重跑批次。默认只展示开发集，`--include-holdout` 另列留出结果，并展示剔除与开发集已知同题或同族后的统计。

## 字段和判定

- 任务用如 `T01`、`R01` 的匿名号。`source` 的 `quote`、`spec`、`partial` 表示可核原话、可核卷单、部分还原。`split` 取 `dev` 或 `holdout`。`hard` 与 `preferences` 按请求分别列代号。独立技术提示可单列在 `advisories`，`goal` 和 `difficulty` 只写匿名概括。
- `count` 无依据时为 null。`count_basis` 取 `request`（默认）、`teacher` 或 `spec` 时按确切题数核对，多给和少给都检查。`historical_length` 只作比较，`teacher_preference` 可协商。题数依据优先于手填的 count 检查项，不能调整目标数来消除缺额。
- 运行记录 `ok`、`shortfall` 或 `failed`。`question_ids` 按实际卷序，`family_ids` 如有则一一对应。`requested_count` 须与冻结目标一致。未出稿时题序为空。失败和缺额附 `reason`、`evidence`。有据缺额另给 `reason_code` 和可核的 `maximum_fill`，或用 `shortage_evidence` 指向能解释全部缺额的独立检查。要求 10 题而最多选 8 题，实交 5 题时，只有 2 题能由供给上限解释，余下 3 题仍需核实。
- `seconds` 为工具耗时，`wall_seconds` 为实际经过时间。`queries`、`inspected`、`attempts`、`failed_calls` 分列检索次数、查阅题数、出稿尝试和失败调用。缺测留空，不估算人工节时。
- 检查和评审均须带相同的任务号、批次号和有序题号。建议在重跑前用模块的 `digest(task)` 冻结整条任务，作为运行的 `task_sha256`。核对同题序但不同材料时，三方独立校验同一材料清单，用 `artifact_sha256` 绑定。摘要按 UTF-8、键排序、无多余空格、不转义中文的 JSON 计算 SHA-256。汇总工具校验输入之间的一致性，原文件的真实性及证据可读性由各采集环节核实。
- 每个检查项由 `key`、`status`、`evidence` 组成，`origin` 可标 `audit`、`review` 或 `manual`。状态取 `pass`、`fail`、`warn` 或 `unknown`。确认通过须在该项内声明 `coverage=whole` 或给出覆盖全卷的 `question_ids`。仅在表头列出卷序不足以证明已逐题核对。确证违规须有全卷依据或明确指向涉题。已知同 ID 重用按硬条件检查。同族在 `family_policy=strict` 下严格核对，日常 `prefer_distinct` 只提示。普通版式 `layout` 与结构 `structure` 只提示。漏题、错版、泄露答案等有据问题另列相应硬条件。
- 评审按 `reviewer_id` 分席，`reviewer_type` 取 `codex` 或 `teacher`，`blind` 按实际填写。模型非盲意见不能单独定级。`items` 每题一条，动作可为 `keep`、`adjust`、`replace` 或 `unknown`。逐题证据、全卷三项判断和评审依据分别保留。可附 `reason`、有据问题代号 `issues` 和待核事项 `flags`。不得把模型意见当成教师评分或实际换题记录。
- A 可直接用，B 少量调整，C 大量重选重编，D 未达到核心目标或确证违反硬条件。纸面等级按资料可评的首稿统计。综合结论另查硬条件和来源，有据的硬错从严，缺核、评审分歧和部分重建保留限制。合理缺额、运行失败及证据不足单列。未出稿不以零题判卷面违规。

报告目录中，`summary.md` 列出出稿分母、各来源、独立需求和原题单分组、等级、优先级及逐卷判断。`details.csv` 每份交付一行。`report.json` 保留关联后的检查、逐题证据、汇总和各表摘要。同一组的多个交付结论不一致时标为混合，不取最高分或按多数票覆盖。
