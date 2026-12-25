# AI 协作规范

本文件约定 AI 助手操作物理题库时的检索映射、组卷规范与入库门禁。源码版测试使用 `tests/run_all.py`；日常修改运行相关回归脚本，检索评分重建或定向检索功能变更时核对对应检索阈值。解释器路径、CLI 命令与卷单格式统一见 [README.md](README.md)。

学生记录、个人路径、工作稿和模型输入只保存在本机。学情示例和测试使用虚构学生。仓库只跟踪 `examples/gaokao_sample/` 下经校验的高考真题示例，示例库只读。用 `tools/export_sample_bank.py` 从纯题库重新生成，禁止把日常使用的数据库、全部题卡或导出目录加入 Git。

## 一、口语需求到检索参数

收到自然语言组卷或找题需求时，先拆解学生姓名、已授范围、题数、板块、子专题、题型与难度偏好，再依据 [taxonomy.json](config/taxonomy.json) 定位板块码（例如磁场为 `P11`），按需分组召回并分配题数：

| 口语表达 | 对应 `query_bank.py` 参数 | 说明 |
|---|---|---|
| 重破题 / 思维题 | `--insight-min 2` | 需找关键对象、过程或判据 |
| 少计算 / 轻运算 | `--math-max 1` | 最多代入或一步变形 |
| 轻执行 | `--exec-max 1` | 推理与计算负荷均不超过 1 |
| 情景题 / 联系实际 | `--context-role functional` | 情境对建模起实质作用 |
| 综合压轴 | `--integration-min 2 --insight-min 2` | 跨板块耦合且重破题 |
| 子专题检索 | `--keyword <词> --skill <词>` | 同时传入时取并集召回 |
| 用口语找某种情境、模型或实验 | `--semantic "<描述>"` | 按离线全文与受控词匹配重排。已授进度、题型、难度和用题历史仍用各自参数硬过滤 |
| 严格按题族查题 | `--student <姓名> --unique-family` | 普通检索排除历史同族，结果每族最多一题。日常包按下文卷单策略 |
| 中等难度 / 难度范围 | `--level L3` / `--level L2-L4` | 结合学情，也可重复指定等级取并集 |
| 只要已审定画像 | `--review-status reviewed` | 需要草稿画像时用 `draft` |
| 按年份、题号找广东高考原卷整题 | `tools/gd_originals.py --year <年份> --json` | 先配置本地卷名，按原卷题号返回整题 |
| 近三年广东真题 | `--pool 05 --region 广东 --year-min <当前年减2> --year-max <当前年> --sort year_desc` | 按自然年闭区间。05 池缺年时，用 `--pool 04 --year <缺年> --region 广东 --source-kw <已核实的真题卷名子串>` 补查。合并后按题族去重 |
| 排除合格考 | `--exclude-source 合格考` | 所有出处均命中排除词时才排除。另有未命中出处或没有出处的题保留 |
| 不要磁场之后的超纲题 | `--up-to 磁场` | 已确认按 P1–P11 学完时用。跳章改用重复的 `--allowed-topic`。默认只收范围已核全题，使用未核全候选需明确指定 `--scope-mode best-effort` |
| 指定考点、模型、方法 | `--concept <词> --model <词> --method <词>` 或重复 `--term <词>` | 取交集，默认至少一个指定词是主项。`--term` 不限维度，按标准 ID、标准名或登记别名解析。见 [受控词表](config/concepts.json) |
| 允许全部指定词只有副项或先备关联 | `--role any` | 去掉交集的主项要求。明确指定 `primary`、`secondary` 或 `prereq` 时，每个指定词都须满足该角色 |
| 排除特定模型 / 题干术语 | `--exclude-keyword <词>` 或 `--exkw <词>` | 题干、事实、破题、技能标签 JSON 命中任一词即排除 |
| 只要带图 / 无图 | `--has-images true` / `--has-images false` | 也接受 `yes` / `no` |

参数组合、排序、进度筛查与活动画像版本的完整语义见 [README.md](docs/usage.md#检索参数)。

## 二、组卷与教案规范

### 硬约束
- **范围与避重**：范围沿用档案中明确登记的已授集合；需要结合学情或档案不清楚时用 `student_profile.py show --student <姓名>` 查看。跳章只用明确已授集合，按需在卷单写 `allowed_topics`，手选用重复的 `--allowed-topic`。草稿允许历史覆盖未完成，报告缺项并提示仅排除已知历史。正式采用默认 `strict`，只有教师明确接受已知历史范围时才选 `known-only`。两种题族策略都硬排除已知用题或作答的同 ID。题族 `strict` 排除历史同族且卷内每族最多一题。日常卷单默认 `prefer_distinct`，优先不同新族，缺额时允许同族的不同 ID 并报告复用次数。候选不足时指出受限条件。手选与教案允许有意选用同题族不同 ID，并报告复用；重复 ID 不放行。广东模拟卷沿用严格题族规则。
- **草稿与正式采用**：日常包用 `build_exam.py --spec <卷单> --output-dir <工作目录>` 冻结题序并生成只读双版草稿。需要预检或换题时使用 `check_pack.py`。新包用活动版本的已评级整题画像，锁包按原版本和素材快照重导出。收到明确的正式采用指令后用 `build_exam.py --adopt <工作目录>`，这是唯一正式记账入口。采用时复核题目当前状态和已授范围，并在同一事务记账。
- **学生版版式**：学生版隐藏难度画像、四维标签、答案、解析、学情和内部审计文字。仅在计算题下保留无框、无标签的作答留白。
- **版式数值**：页面、字体、字号、行距、图片限高和留白范围统一取自 `config/layout.json`，三种模板共用一套口径。改版式只改该文件，渲染与回归都按它核对；留白高度在卷单写 `answer_space_cm`（数值或逐题数组），手选用重复的 `--answer-space 位置=厘米`，范围以该文件为准。
- **卷头命名**：卷名由渲染器拼成 `{卷种} {两位编号}`，副标题是 `{专题}　{生成日期}`，版本名只在页脚出现。卷种须在 `config/layout.json` 的 `header.kinds` 内，专题 2–12 字且不含标点与分隔符；卷单写 `kind` 与 `number`（手选另用 `--kind`、`--number`），`theme`／`subtitle`／`title` 只作专题文本。违规只告警进 `layout_audit.json`，不阻断出稿。工作稿目录为 `<卷种>_<编号>_<生成日期>`。
- **广东模拟卷结构**：仅 `--gd-mock` 受 `config/paper_structure.json` 约束，刷题包与教案不加任何题型或配比限制。模拟卷按 7 单选（各 4 分）+ 3 多选（各 6 分）+ 5 非选择（7/9/10/13/15 分）组织，其中第 11、12 题为实验题，第 13–15 题为计算题且第 13 题模块在热学／光学／振动间随机轮换（不提供指定入口）。配比按三层池化校验：力学＋电磁 71–78 分（允许 68–80）、热学＋光学＋振动 16–21 分（允许 14–26）、近代物理 4 分（允许 4–6），另有单模块护栏；`P17` 实验题按锁中 `scope_snapshot` 所考学科计入对应模块池。槽位题型、第 13 题模块池、三层配比与单模块护栏全部只告警不阻断，出稿结果的 `structure` 字段给出实测分值。
- **工具路由**：刷题包及广东模拟卷用 `tools/build_exam.py` 出稿，专题突破教案用 `tools/build_lesson.py`。

### 学情路线

新生用 `student_profile.py upsert --student <姓名> --no-legacy-history` 建档。教师反馈先用 `note --student <姓名> --text <原话>` 保存，执行任务的 AI 按原话生成带 `evidence` 的 JSON，再用 `ingest --event <ID> --file <JSON>` 确定性入账。已采用包按包号与整题题序定位，外部卷使用明确的卷号与题 ID。仅在影响入账的事实有歧义时提问，未知进度与作答情况保持未知。用 `mastery` 或 `weakness --recommend` 从独立作答证据提取薄弱线索，新推荐照常走组包检查。更正用新 `correction` 事件指定旧值，提示后完成等新观察另记。命令和虚构学生示例见 [命令手册](docs/usage.md)。

### 错题照

- 确认已建档学生后，由收到附件的 AI 按图号与原题号辨认作答和批改，逐项核对查库候选，多小问、跨页和补拍合为同一次作答的同一道整题。每批用 `note --source photo → ingest` 记录，原样保留教师附言，另标 AI 摘录和可取得的附件引用。`evidence` 引用 note 的逐字片段，重试沿用 `event_id`。
- 确证同题与作答归属才写 `results`，其余有据线索用 `external_questions`。回复本次实际写入的成绩数、外部线索数和待补的具体证据。字段与载荷示例见 [错题照小节](docs/usage.md#错题照)。
- 教师明确要求才出强化包或收录。强化按原作答优先、可核实照片主考点补充的顺序选题，辅项和待核只提示。沿用已授范围与真实题 ID 避重，报告库外照片题的精确避重未核实，按 `query_bank → build_exam --spec` 出稿并按既有流程采用。收录走 `prepare_vision_waves.py → merge_vision_cards.py` 和现有发布门禁，保留原事件。

## 入库红线

- **按源分流**：Word 使用 `tools/ingest_docx.py`，文本 PDF 使用 `tools/ingest_pdf.py`，扫描卷使用 `tools/prepare_vision_waves.py`。Word/PDF 经 `tools/merge_cards.py` 预检并发布，视觉转卡经 `tools/merge_vision_cards.py` 发布，详见 [增量入库指南](docs/ingest_guide.md)。
- **发布门禁**：新发布题须具备有效板块、标准答案、解析与活动版本的已评级整题画像。V2 等级须符合共享判级函数。提交时复核活动版本，变化则回滚本批。只补出处的已发布同题沿用现有父题。
- **去重与冲突保护**：已确认命中现库同题时仅追加新出处、不重复建卡；标准答案冲突或信息待核的条目保留在隔离分片中人工复核，不覆盖现库题卡。
- **04 池出处回填**：先运行 `tools/backfill_sources.py --dry-run` 核对分池统计与卷名样本，再用 `--apply` 写入并保存输出的快照路径。需要恢复时运行 `--rollback <snapshot_path>`。已有年份和考区原样保留。
- **受控词归并**：计划归并时先用 `tools/build_concepts.py --dry-run` 复核未归并高频标签，再用 `--apply` 写入。词表配置变化时用 `--sync-vocab` 同步。规则范围状态为 `unverified`。人工或模型核定的关联、人工否决和已经核验的范围须保留。回滚用 `--rollback <snapshot>`。
- **词表升版与精标**：通过 `replaced_by` 迁移退役 ID 的关联和人工否决。精标结果与当前词表版本一致才可回收，覆盖优先级为 `reviewed > consensus > llm > rule`。自动补齐必需板块仅用本批核定且未被人工否决的 `concept` 关联，取 `curriculum_topic or topic_code`，严禁并入旧 `rule` 残留。
- **范围校准与验收**：`complete` 表示教学章节已核全。细标签缺口记 `vocab_gap`，主副项分歧独立处理。关键图、原解等材料确实不足以确定所需章节时才标 `partial`。`strict` 只放行范围内的 `complete` 题。范围或标注变更时使用 本地校准参考集 和 [验收口径](docs/concept_annotation_spec.md) 回放，安全层按实际放行计分，主考层独立验收。本地已封存的校准集严禁修改。
