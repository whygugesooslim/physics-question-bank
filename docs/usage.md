# 高中物理题库命令手册

安装和空库初始化见 [README](../README.md)。以下命令均在仓库根目录执行。macOS 或 Linux 先执行 `PY=.venv/bin/python`，Windows 命令提示符将 `"$PY"` 换成 `.venv\Scripts\python.exe`。命令中的卷单、题号和路径需按自己的库填写。

导出 PDF 时，可用 `--soffice` 或环境变量 `SOFFICE_PATH` 指定 LibreOffice。未指定时会查找本地便携包与系统安装。使用外部模型标注时，应先检查待处理的题目、图片与路径，避免混入学生资料。

## 选择题库

运行 `python3.12 examples/demo.py` 可直接查询内置真题。安装组卷依赖后，运行 `"$PY" examples/demo.py --export 交付/高考示例` 即可按演示的选题结果出卷。

| 入口 | 读取位置 | 用途 |
|---|---|---|
| `query_bank.py --sample` | `examples/gaokao_sample/` | 只查示例，支持年份、考区、难度、教学进度、题族和语义检索 |
| `build_exam.py --sample --ids ...` | 同上 | 手选真题，生成通用双版草稿，不接收学生姓名 |
| 不加 `--sample` | 根目录 `db/` 和 `cards/` | 查询或使用自己的完整库，学情与正式采用只在这里处理 |

两套库各自读取相邻的语义索引和题卡。缺少根库时，默认检索提示安装方式，不会悄悄切到示例数据。要自行挑选，先运行第一行，按每题开头的 ID 修改第二行，输出目录请使用新目录。

```sh
"$PY" tools/query_bank.py --sample --year 2024 --topic P5 --level L2 --up-to P5 --limit 10
"$PY" tools/build_exam.py --sample --ids Q2f57a5e1748d4af899a8305d Q2a5519f95de9f9610a25efd7 --theme 天体运动 --number 01 --up-to P5 --output-dir 交付/手选示例
```

## 核心概念

- **可用状态（`ready`）**：题卡通过发布门禁。新选题还要求当前活动版本有已评级整题画像。
- **题族（`family_id`）**：同一母题的不同题号或轻微变式共享同一 `family_id`。日常刷题包优先选不同题族，要求避开所有同族变式时用严格策略。
- **四维画像**：保存信息提取（`info`）、核心破题（`insight`）、关系整合（`integration`）、推理负荷（`reasoning_load`）、数学负荷（`math_load`）五项原始分。SQLite 生成展示用的 `execution = max(reasoning_load, math_load)`。检索可分别筛选推理和数学负荷。
- **题源池（`pool`）**：区分题源类型，`04` 为常规/模拟试卷，`05` 为十年高考真题，`03`/`06`/`07`/`08` 等用于教辅与扫描题源。
- **视觉转卡（原“方式 B”）**：面向整页扫描 PDF 或纯图 Word 的入库流程，通过原页裁切、视觉模型转录正文与公式，并单独裁剪物理插图。

## 日常刷题包

新生首次建档时声明无待迁旧档。出包按档案中明确登记的进度和教学要求拟定 `pack_spec.json`。需要结合学情或档案不清楚时，用 `show` 查看已授板块、历史覆盖、作答表现和最近事件。

```sh
NAME=测试_小林
"$PY" tools/student_profile.py upsert --student "$NAME" --no-legacy-history
"$PY" tools/student_profile.py show --student "$NAME"
WORK=shards/packs/work_001
"$PY" tools/build_exam.py --spec pack_spec.json --output-dir "$WORK"
# 收到明确的正式采用指令后执行
"$PY" tools/build_exam.py --adopt "$WORK"
```

卷单示例使用虚构学生 `测试_小林`。按题型、等级等联合条件填写各组题数。

```json
{
  "student": "测试_小林",
  "pack_number": "练习05",
  "theme": "阶段巩固",
  "allowed_topics": ["P1", "P2", "P5"],
  "history_policy": "strict",
  "family_policy": "prefer_distinct",
  "groups": [
    {"id": "choice", "count": 2, "filters": {"question_types": ["单选"], "levels": ["L2", "L3"]}}
  ]
}
```

- **范围**用明确已授的板块集合。跳章按示例列出 `allowed_topics`，也可省略范围以沿用档案里明确登记的已授集合。只有确认按教材顺序学完时才用 `up_to`。没有明确范围时返回 `SCOPE_REQUIRED`。范围默认 `strict`，仅选已核全且合规的题；显式 `"scope_mode":"best-effort"` 可放行声明范围内未核全的题。
- **卷单或手选指定的范围**可补充档案中尚未登记的板块。两种范围模式都会剔除已登记为未授（`not_taught`）的板块，出稿结果用 `excluded_not_taught` 列出剔除项。指定范围全部被剔除时返回 `OUT_OF_SCOPE`。换题和首次采用都会按最新进度复核，新增已授板块不会扩大原锁范围。
- **历史覆盖**空表可能仍是 `unknown`。历史覆盖未完成时草稿照常生成，报告未决信息和「仅排除已知历史」，并排除已知用题和作答的同 ID。正式采用默认 `strict`，覆盖未完成时阻断。教师明确接受仅排除已知历史时，可在卷单填 `"history_policy":"known-only"`，或采用时加 `--history-policy known-only`。检查或换题沿用锁中的策略。
- **硬避重与题族**在两种题族策略下都排除已知用题和成绩里的同 ID。题族 `strict` 还排除历史同族，卷内每族最多一题。日常卷单默认 `prefer_distinct`，优先新族且卷内各异，缺额时才允许不同 ID 的同族题，锁中列出历史同族及卷内同族复用次数。配额不足时先看缺额报告，再决定是否调整条件。
- **版本、版式与出稿**新包选用活动版本的已评级整题画像，合法 `draft` 可用，未评级题排除。锁包始终按原题序、画像版本、题卡和素材快照重导出。检查和渲染只读主库，可直接生成学生版与答案版草稿。刷题包、广东模拟卷与专题教案共用 [config/layout.json](../config/layout.json) 中的页面、字体、字号、行距、插图限高、留白范围及结构化卷头（`{卷种} {两位编号}` 与 `{专题}　{生成日期}`），`layout_audit.json` 记录当前版式指纹 `layout_sha256`；卷单可附带 `kind`、`number` 与 `answer_space_cm`（单值或逐题数组）。
- **刷题包卷单**用 `pack_number` 记账和定位批改记录，用 `number` 指定卷头和默认目录的编号。省略 `number` 时取包号末尾的数字。上例卷头为「刷题包 05」，另填 `"number":7` 则显示「刷题包 07」，两者记账都用「练习05」。
- **插图审计**按题核对双版 Word 中插图的内容摘要和出现次数。Word 漏图、学生版出现答案或解析专用图、PDF 图片总数少于对应 Word 都会导致审计失败。题面提到插图却无图无表，或 PDF 题序可核对但单题图片数偏少时，按 `layout_audit.json` 中的 `warnings` 核对原题或跨页位置。各版逐题计数见 `images_by_question`。
- **正式采用**只用 `build_exam.py --adopt`，接受工作目录或锁文件。首次采用复核题目当前 ready 状态与已授范围，审计通过后同一事务登记包、用题历史和系统采用事件，并记录实际历史覆盖策略。重复采用幂等。学生版隐藏答案、解析、难度画像、学情和内部审计文字，仅在计算题下保留无框、无标签的作答留白。

### 手选与普通检索

```sh
"$PY" tools/query_bank.py --topic P11 --keyword 复合场 --skill 复合场 \
  --insight-min 2 --math-max 1 --unique-family --student "$NAME" --limit 40 --json
"$PY" tools/build_exam.py --student "$NAME" --number 01 --theme 动量复习 \
  --up-to 动量 --ids "$ID1" "$ID2" --output-dir "$WORK"
```

- `query_bank.py` 默认仅筛 `ready` 题，同时传入 `--keyword` 与 `--skill` 时取并集。普通检索用 `--student` 同时排除已用或作答的同族题，并按已登记进度筛选，指定 `--id` 也一样。没有进度记录且未指定教学条件时仍可只做历史避重。`--unique-family` 使返回结果每族最多一题，也可单独使用。自然语言需求到查询参数的映射见 [AGENTS.md](../AGENTS.md)。
- `--ids` 按给定顺序核验真实整题与当前已评级画像，并冻结题卡和素材。手选允许同题族的不同 ID，禁止重复 ID，报告同族复用；可用 `--kind` 指定受控卷种，用 `--hide-source` 隐藏题头出处（默认显示），用重复的 `--answer-space 位置=厘米` 指定计算题留白。带学生时检查用题、作答历史及已授范围。范围可用 `--up-to` 或重复的 `--allowed-topic` 明确提供，也可沿用档案中明确登记的已授集合。缺范围报 `SCOPE_REQUIRED`。省略 `--student` 可生成通用练习草稿。
- `check_pack.py --spec pack_spec.json --out "$WORK"` 可单独预检和冻结，也支持换题。`--spec` 出稿遇到转换失败时，可用已保存的锁通过 `--lock` 重新渲染。非空输出目录不可复用。
- 草稿目录包含 `pack_lock.json`、`cards/` 素材快照、双版可编辑 Word、双版 PDF 和 `layout_audit.json`。省略 `--output-dir` 的手选刷题包放在 `交付/_出卷工作稿/<学生或通用>/<卷种>_<编号>_<生成日期>/`。草稿始终只读主库，`--no-record` 是兼容别名。
- `--lock` 可接收手选锁或 `check_pack.py` 联合选题生成的锁。题序、画像与素材从快照读取。默认在锁旁更新双版与审计，也可用 `--output-dir` 导出到另一工作目录。不同锁需要独立工作目录。若手工改动 Word 或 PDF，原审计随即失效，可用同一锁重新渲染与审计。

旧卷可用 `check_pack.py --import-legacy "$MANIFEST" --rubric-version "$ORIGINAL_VERSION" --out "$WORK"` 转换归档，版本取原卷可核实的量规版本。旧 `exam.json` 须保留 `student`、`number`、`theme`、`ids`、`rubric_version`，另有可追溯的 `version_source` 和按 `ids` 顺序归档的 `ordered_items`。每题须有 `question_id`、`family_id`、原版 `profile_snapshot`、`card_render_digest` 和 `asset_digests`，题卡和素材存放在清单旁的 `cards/<ID>/`。缺失或无法核验时返回 `LEGACY_LOCK_INCOMPLETE`。转换只生成可重导出的锁与快照。

### 检索参数

| 参数 | 用法 |
|---|---|
| `--level` | 按当前画像的综合等级筛选。支持 `--level L3`、`--level L2 --level L3`、闭区间 `--level L2-L4`，重复取并集 |
| `--reasoning-max`、`--math-max`、`--exec-max` | 分别限制推理负荷、数学负荷和两者的最大值，取整数 0–3，可同时使用 |
| `--review-status` | 画像审核状态，取 `draft` 或 `reviewed` |
| `--pool` | 题源池，可重复取并集，如 `--pool 04 --pool 05` |
| `--year`、`--year-min`、`--year-max` | `--year` 可重复指定精确年份。最小、最大年份为闭区间边界，与精确年份条件同时生效 |
| `--region`、`--source-kw` | 分别匹配考区和出处路径或卷名子串，每项可重复取并集。例如 `--region 广东` 也匹配 `广东理综` |
| `--exclude-source` | 可重复。仅当一道题的每条出处都命中至少一个排除词时才排除。任一出处未命中则保留，无出处的题也保留 |
| `--exclude-topic` | 可重复，按板块码或板块全名排除 |
| `--exclude-keyword`、`--exkw` | 可重复，排除题干、事实、破题或技能标签 JSON 中命中任一子串的题 |
| `--has-images` | 按学生题面插图标记筛选，取 `true` / `yes` 或 `false` / `no`。统计题干、小问、各级选项及其中表格里的图，排除答案、解析、存档原图和 OLE 公式预览 |
| `--semantic` | 用教师口语描述给全部合规题重排。仍用独立的题型、难度、进度等参数执行硬过滤 |
| `--teaching`、`--taught-through` | 分别指定主练目标和解题进度，可单用或合用。教学筛选只放行已核实的题，即使传入 `best-effort`，待复核题也不入选 |
| `--teaching-scope` | 用 JSON 指定章内上限和排除词，按严格模式筛选。可与口语目标及显式板块集合合用 |
| `--concept`、`--model`、`--method`、`--term` | 受控词接受标准 ID、标准名或登记别名。前三项优先在指定维度解析，`--term` 不限维度。同参数多值和跨参数均取交集。见 [受控词表](../config/concepts.json) |
| `--role` | 显式指定 `primary`、`secondary`、`prereq` 时，每个指定词都须符合该角色。`any` 接受任意角色。省略时，每个词都须关联，且其中至少一个是主项 |
| `--up-to`、`--allowed-topic` | 按已授进度筛题，二者互斥。`--up-to P11` 按 P1–P17 数值顺序含 P11，跳章进度逐个指定 `--allowed-topic`。两者均接受板块码或全名 |
| `--scope-mode` | `strict` 默认只放行范围已核全的 `complete` 题。`best-effort` 也可放行未核全的题。两种模式均拦截任何已知超界板块 |
| `--sort`、`--seed` | `relevance`（默认）、`year_desc`、`level_asc`、`level_desc`、`random`。随机排序可指定整数种子，如 `--sort random --seed 42` |
| `--offset`、`--limit` / `-n` | 从偏移量开始分页，默认 `0`，默认返回至多 `20` 题 |
| `--json`、`--with-meta` | `--json` 默认输出数组。加 `--with-meta` 返回带 `total`、`offset`、`limit`、`items` 的对象 |

题源池、年份、考区、出处子串必须由同一条出处满足。指定其中任一条件时，JSON 每题的 `matched_sources` 列出实际命中的出处，含 `pool`、`year`、`region`、`source_file` 和原题号 `source_question_no`。单独使用 `--exclude-source` 时不返回该字段，排除条件仍在整道题的所有出处上独立判定。关键词保留精确子串检索，支持一两个字的物理词。

默认排序按最高命中项排序，依次为技能标签、破题、事实、题干，随后按全出处的最新年份降序。未传关键词或技能词时直接按最新年份降序。同分题用稳定散列打散，年份和等级空值均置后。用了 `--unique-family` 时，先按相同排序规则取每族首题，再计数和分页。JSON 每题新增 `sources`，含全部出处的去重池号 `pools`、最新年份 `latest_year`、去重考区 `regions` 和一条示例路径 `sample_source`。文本末尾显示筛选及去重后的总数、当前返回数和偏移量。

“排除合格考”用 `--exclude-source 合格考`。“不要磁场之后的超纲题”要按该生实际已授范围套用板块筛选，板块顺序和课堂进度的对应规则见 [AGENTS.md](../AGENTS.md)。

### 广东高考原卷

```sh
"$PY" tools/gd_originals.py
"$PY" tools/gd_originals.py --year 2024 --year 2026 --json
```

完整包已配置 2024–2026 年广东原卷。自行建库时，从[模板](../config/gd_originals.example.json)复制一份到 `config/gd_originals.json`，按自己的原卷填写年份、版本、分值与题源相对路径。路径须与库中的 `source_file` 一致。工具按卷名和原题号查找 04 池整题。可重复指定 `--year`。JSON 的 `items` 按年份和题号排序，`missing` 报告缺少原卷出处或未通过当前选题检查的题位。

模板中第 1–7 题各 4 分，第 8–10 题各 6 分。第 11–15 题只标合计 54 分，逐题 `points` 留为 `null`。`7/9/10/13/15` 是广东模拟卷的默认配分。

### 受控词与已授进度

```sh
"$PY" tools/query_bank.py --teaching "出点牛二的题" --taught-through "刚学牛二" --json --with-meta
"$PY" tools/query_bank.py --term P3.newtons_second_law --role primary --teaching-scope '{"stage_limits":{"P3":"牛顿第二定律入门"},"exclude_terms":["P3.newtons_third_law"]}' --json --with-meta
"$PY" tools/query_bank.py --concept 牛顿第二定律 --model 轻绳与轻杆模型 --method 正交分解 \
  --up-to 磁场 --scope-mode best-effort --unique-family --json --with-meta
```

有档案进度时，默认只用已授集合，保留跳章。未登记进度且未指定范围或教学要求时，单用 `--student` 只做历史避重。显式 `--allowed-topic` 或 `--up-to` 可补充未知板块，不能覆盖明确未授。章内上限只限制对应板块。未指定学生及板块集合时，查题按最远的指定阶段向前累计。仅给口语目标时，能定位阶段的目标沿用教学顺序推断。带学生且要求教学筛选时，缺进度要明确给出已授板块。

`stage_limits` 填板块码与[阶段全名](../config/teaching_stages.json)或本章从 1 起算的序号。`exclude_terms` 填[受控词 ID](../config/concepts.json)列表。两项至少填一项。主练目标仍用 `--teaching` 或受控词和角色参数。主项、副项、先备及逐问核查登记的必需知识都受限制，独立小问缺少相应的阶段依据时待复核。

手选、教案和个人广东卷可用相同的 `--teaching-scope` 参数。普通卷单和个人广东卷单可在顶层填 `"teaching_scope": {"stage_limits":{"P3":2}}`。普通卷单还可在 `groups[].filters` 里填写。整卷、组内和口语进度同时生效，章内上限取更早者，排除词合并。换题、首次采用时按冻结限制和当前进度复核。

`--json --with-meta` 的 `teaching` 给出主练目标、进度依据、允许范围和冲突。`inferred` 表示是否推断了进度，`unresolved` 为真时先确认教学要求，自动入选为零。`review_count` 统计去重前的待复核题，`review_examples` 最多列 5 个题号及原因。

受控词按归一化后的完整词匹配。指定维度未命中时，跨维度的唯一命中会自动采用其实际维度并在标准错误流提示。未知或歧义词会报错并列出候选。`--role` 需与至少一个受控词参数合用。原有 `--keyword`、`--skill` 和 `--tag` 仍查原始题干和画像字段。

进度门禁同时检查题目板块、全部已登记必需板块和所有角色的 `concept` 关联，以及教学阶段表中有明确位置的模型，并在题族去重前执行。跨章模型和方法的默认板块只用于归类。P17 随章实验按考点的随章板块和已登记必需板块判断，独立实验按 P17。规则归并生成的范围为 `unverified`，可用 `best-effort` 检索已知范围合格的题。

JSON 每题返回精简 `concepts` 和 `scope_status`。有进度条件且使用 `--with-meta` 时，`scope_summary` 按去重前候选题数统计模式放行数 `eligible`、已知超界数 `out_of_scope`、范围内未核全数 `unverified`。普通检索用 `best-effort` 时最后一项已计入放行数。启用教学筛选时，`out_of_scope` 还包含主练目标不符的题，`unverified` 只计待复核题。分页的 `total` 仍按去重选项统计。

### 选题复核与改稿

预检、换题、草稿工作报告和已有锁检查都可看 `selection_review`。每类最多展开两条线索，其余题位见 `omitted_positions`。先核对相近题的思路步骤和后续任务，保留有用的铺垫与对照；指定方法训练可以明示方法，独立选法时应隐去提示；若低计算负荷的题在原解中多次代入数值，回看实际计算步骤。这些提示供人工核对，保持原有选题和准入规则。

```sh
# 回看前稿。换题只指定需要更改的位置，NEW_WORK 为独立空目录
"$PY" tools/check_pack.py --lock "$WORK/pack_lock.json"
"$PY" tools/check_pack.py --lock "$WORK/pack_lock.json" --swap "3=$NEW_ID" --out "$NEW_WORK" \
  --revision-reason '新增要求=把第3题改为独立选法练习'
# 已有两稿时直接对照，先新后旧
"$PY" tools/check_pack.py --lock "$NEW_WORK/pack_lock.json" --compare "$WORK/pack_lock.json"
```

`--swap` 自动返回 `revision`，与 `--compare` 一样按题目 ID 区分原位保留、调序、移出和换入，另列保留题的题面、答案、解析变化，以及能核实的版式参数和页数。两种命令都可重复附 `--revision-reason '新增要求=依据'` 或 `--revision-reason '原稿缺陷=依据'`，随本次工作报告返回。

### 题目核查

日常卷单用 `check_pack.py --spec pack_spec.json --out "$WORK"` 预检并冻结到独立空目录，手选和广东模拟卷看草稿工作报告。`question_qa` 给出同版已审数 `checked`、未审数 `unreviewed` 和按题位列出的 `hints`。先看 `focus`，再看 `standard`。自动提示只安排核查顺序，不能证明物理正确。按高中物理课堂评分标准审题，题干、题图和实测数据优先，未说明的条件按常用模型理解，题设、答案、解析分开判。

```sh
"$PY" tools/question_qa.py export --ids Q00112233445566778899aabb --out review.jsonl
"$PY" tools/question_qa.py check --file review.jsonl
"$PY" tools/question_qa.py check --file review.jsonl --apply
```

导出文件须尚不存在，填写审核代号 `reviewer` 和各单元的 `conditions`、`answer`、`solution`（`ok` / `wrong` / `disputed`）、`required_topics`、`required_terms` 与 `evidence`。先用不带 `--apply` 的 `check` 校验，确认后用 `--apply` 登记。普通检索、新锁和首次采用均拦截已知错题、未决争议、失效审定和不合进度的题。

**备份、恢复与换库**：审题记录属于全库，单个学生的导出文件不包含这批记录。换库前在原库备份，目标库先预检再 `--apply` 补入缺失记录：

```sh
"$PY" tools/question_qa.py backup --out shards/question_qa.json
"$PY" tools/question_qa.py restore --file shards/question_qa.json
"$PY" tools/question_qa.py restore --file shards/question_qa.json --apply
```

也可将 `--file` 指向含审题表的每日 SQLite 恢复点。若目标库同题号材料已变更或无法核实，`stale_ids` 与 `unreadable_ids` 会列出须重新审定的题；完全相同的记录自动跳过；缺题、目标已有不同审定或备份损坏时整批拒收。

### 离线全文与语义重排

```sh
"$PY" tools/build_semantic_index.py
"$PY" tools/query_bank.py --semantic "碰撞后粘在一起，求机械能损失" \
  --up-to P7 --level L2-L4 --type 计算 --unique-family --json --with-meta --limit 5
```

新库通过 SQLite 触发器记录检索语料变更。旧库可运行 `python tools/build_semantic_index.py --enable-revision` 一次，安装触发器并重建索引。常规重建省略该参数。未升级的库和旧索引仍用完整摘要核验。题卡正文和选项变更须按修订流程写入新路径，学情记录不影响语料版本。

索引使用共享的中文二元组预切分，保留独立物理量、英文、数字及运算符词元。SQLite FTS5 用 `unicode61` 分词，按受控词名称及别名、破题、事实、题干、选项依次加权计算 BM25。描述识别到的词表 ID 再给对应题加分。无受控标签的题仍可用题干、画像或活跃题卡的选项召回。

全部合规题参与排序。语义分数为主序，`--sort` 用于同分时排序。随后选题族代表，再执行分页。带有效语义词元且使用 `--json --with-meta` 时，`semantic_matches` 统计硬过滤后得正分的题，`total` 统计含零分题在内的合规候选。使用 `--unique-family` 时两项均按题族计数。空描述或纯分隔标点走常规排序。省略 `--semantic` 时不打开旁路索引，原有输出格式与顺序照常。

旁路文件为 `db/semantic_index.sqlite3`，构建工具核验临时文件后原子替换。过期判断使用同一批语料的题目 ID、题干、活跃题卡修订路径、活动整题画像的 facts 与 key_move、考点关联及活动版本指纹，并校验词表和分词版本。学情操作不触发索引过期；旧索引可用上述构建命令重建。FTS5 不可用时改用纯 Python 二元组 BM25，索引缺失或过期时读取当前主库与活跃题卡，两种情况都在标准错误流提示。构建和查询无需新增依赖或联网。macOS 已实测，Windows 待实机验证。

### 同步受控词表与规则归并

```sh
"$PY" tools/build_concepts.py --dry-run
"$PY" tools/build_concepts.py --sync-vocab
"$PY" tools/build_concepts.py --apply
"$PY" tools/build_concepts.py --rollback "$SNAPSHOT"
```

干跑报告归并覆盖、变更及未归并标签。词表配置变化时同步词表，计划归并时先干跑并核对再应用。应用保留人工和模型审定关联、人工否决及已核范围。回滚使用输出的 `shards/_snapshots/` 快照；涉及记录有后续更新时整批中止。

`replaced_by` 迁移退役 ID 的关联与否决。精标回收的词表版本须与当前版本一致，覆盖优先级为 `reviewed > consensus > llm > rule`；必需板块只从本批确认且未被否决的 `concept` 关联补齐。角色、范围状态及验收口径见 [闭卷标注与验收](concept_annotation_spec.md)。

### 生产考点扫描与分波合库

此功能面向已有大规模题库和校准集的使用者。完整包随附校准集。自行建库时，扫描工具要求在本机准备 `tests/fixtures/concept_gold.jsonl`，包含主库中 90 个不同题号，每行 JSON 含 `question_id`。扫描会排除这些题及其题族。

生产扫描使用 Codex CLI。用 `--model` 指定模型，或在[本机标注配置](concept_annotation_spec.md#批量与合议)中设置 `scan_model`。`--prepare-only` 只在本机准备任务。续跑时模型名必须与首次记录一致。

```sh
SCAN=shards/concept_full_next
"$PY" tools/run_concept_scan.py --model "$MODEL" --mode full --batch-size 20 --workers 8 --auto-merge --out-dir "$SCAN" --prepare-only
"$PY" tools/run_concept_scan.py --model "$MODEL" --mode full --batch-size 20 --workers 8 --auto-merge --out-dir "$SCAN"
```

首次运行按主库当前待核题冻结任务。全扫默认目录为 `shards/concept_full/`；新批次用 `--out-dir` 指定独立目录。续跑沿用目录与冻结参数。结果、进度和合库快照按波保存，失败题进入 `retry_queue.jsonl`，余量见 `final_scan_summary.json` 的 `retry_remaining`。

`--mode batch500` 用于抽样试扫，默认写入 `shards/concept_batch500/`。`--auto-merge` 仅用于全量扫描。合库完成后重建语义索引。

### 活动难度版本与兼容迁移

`bank_meta.active_rubric_version` 是运行时活动版本的唯一来源。新库和缺少该键的旧库均默认使用 `4d-v2`。已明确登记的版本保持不变。V1 已退役，仅保留历史兼容，旧分数不能直接改标为 V2。更新已有库可单独运行：

```sh
"$PY" tools/init_db.py --migrate-profiles-only
"$PY" tools/build_semantic_index.py
```

画像迁移可重复执行，保留旧画像及学生记录。查询、新选题、推荐和新题发布使用当前版本的已评级整题画像，包含合法的 `draft`。按锁重导出沿用已锁画像版本。`--all-status` 供诊断。V2 未解决画像以 NULL 保存，历史与成绩报表保留事实行并标为「未评级/缺画像」。JSON 输出中的 `rubric_version` 标明本次难度解释版本。

新题发布在落库事务内复核活动版本，版本变化返回 `RUBRIC_VERSION_CHANGED`，按新版本重新准备输入。同题只补来源时沿用已发布父题。历史读取可通过 `tools/profile_rules.py` 显式指定版本，按指定版本读取整题画像。

评分提示词模板见 [profile_v2_production_prompt.txt](../config/profile_v2_production_prompt.txt)。

### 离线重建题族

```sh
RUN=shards/family_v2/run_001
"$PY" tools/rebuild_families.py --dry-run --out "$RUN"
"$PY" tools/rebuild_families.py --apply --plan "$RUN/plan.json"
"$PY" tools/rebuild_families.py --resume "$RUN"
"$PY" tools/rebuild_families.py --rollback "$RUN"
```

题面与选项按顺序比较，图片校验文件摘要后按解码像素比对。已有题族优先保留原编号，人工分组受保护。

先检查 `plan.json` 中的合组、拆分和疑难项。应用前暂停入库与题族维护。中断后用同一目录续跑或回滚。回滚会恢复本批题族、题卡指针和范围摘要。

### 索引升级与 04 池出处回填

```sh
"$PY" tools/init_db.py
"$PY" tools/backfill_sources.py --dry-run
"$PY" tools/backfill_sources.py --apply
"$PY" tools/backfill_sources.py --rollback "$SNAPSHOT"
```

`init_db.py` 可反复执行，为既有库补齐复合索引。回填干跑以 JSON 显示各池待查、拟更新、补年份、补考区条数及抽样。应用时仅写 04 池已有空值，按最内层卷名提取。届别和缺少明确学期的学年保留空年份，泛称全国卷或多省联考保留空考区，清单引用和分类汇编跳过。成功写入后输出快照路径，重新执行无更新时快照为 `null`。回滚命令中的 `$SNAPSHOT` 使用应用时输出的路径。若快照涉及的出处已被后续变更或删除，整批回滚会中止。

### 广东模拟卷与专题教案

```sh
"$PY" tools/build_exam.py --gd-mock "$SPEC" --output-dir "$OUT"
"$PY" tools/build_exam.py --gd-mock "$SPEC" --student "$NAME" --pack-number "模拟练习31"
"$PY" tools/build_lesson.py --spec "$SPEC" --output-dir "$OUT"
"$PY" tools/build_lesson.py --lock "$OUT/pack_lock.json"
```

- **广东模拟卷**：新刷题包、广东模拟卷和教案的双版默认在题头显示出处（需隐藏时在卷单顶层写 `"show_source": false`），冻结时保存出处，按锁重导出时沿用快照。`single_choice` 放 7 道单选 ID，`multiple_choice` 放 3 道多选 ID，`non_choice` 放 5 道实验、计算或填空对象（总分 54 分，默认 `7/9/10/13/15` 分，可通过 `points` 调整，也可用 `kind`、`number` 与 `answer_space_cm` 指定卷头和留白）。仅 `--gd-mock` 依据 [config/paper_structure.json](../config/paper_structure.json) 校验非选择题槽位（第 11、12 题为实验题，第 13–15 题为计算题且第 13 题模块在热学／光学／振动间随机轮换，不提供指定入口）、三层池化配比与单模块护栏（`P17` 实验题按锁中 `scope_snapshot` 所考学科计入对应模块），全部只告警不阻断并写入 `layout_audit.json` 与出稿结果的 `structure` 字段。
- **个人广东卷**：须同时提供学生和记账包号（命令行 `--student` 与 `--pack-number`，或在卷单写 `"student"` 与 `"pack_number"`）。沿用档案已授集合，也可配合 `allowed_topics`、`up_to` 或 `teaching_scope`；严格排除已用、已答题及同族，历史不全时默认阻止正式采用。两项都省略时为通用卷。
- **专题教案**：包含年级、时长、时间轴、基础要点、分模块课堂题（标注必讲/机动与教学提示）和课后作业；基础要点中的公式使用成对 `$...$`。
- 两者均会校验卷单结构并冻结素材，输出双版 Word、PDF 和审计。广东模拟卷严格按题族去重，教案允许同题族的不同 ID 并报告复用，重复 ID 不放行。教案至少一个模块、每个教学单元至少一道题，题目数量和口诀按教学需要安排。计算题可通过 `answer_space_cm` 设置作答留白。省略 `--output-dir` 时默认输出到卷单或锁所在目录。`--gd-mock` 每次从主库核验固定题型和当前画像。专题教案可省略学生做通用草稿，也可带 `--student`、已授范围和可选的 `--number` 冻结。复用普通选题锁做教案时，同时传入题目与顺序一致的 `--spec` 以提供教案结构。

## 学生学情

批改后先保存教师原话，取返回的 `event_id`。执行任务的 AI 根据原话生成 `parsed.json`，再交给 `ingest` 确定性校验并在事务中入账。

```sh
"$PY" tools/student_profile.py note --student "$NAME" --text '练习05第2题独立做错了' --json
"$PY" tools/student_profile.py ingest --event "$EVENT_ID" --file parsed.json
"$PY" tools/student_profile.py mastery --student "$NAME"
"$PY" tools/student_profile.py weakness --student "$NAME" --recommend --limit 8
```

```json
{
  "schema_version": 1,
  "student": "测试_小林",
  "results": [
    {"pack_number": "练习05", "ordinal": 2, "status": "wrong", "assistance": "independent",
     "error_type": "unknown", "evidence": "练习05第2题独立做错了"}
  ],
  "progress": []
}
```

- 每条事实的 `evidence` 取原话中的连续片段。已采用包按 `pack_number` 和整题 `ordinal` 定位，外部卷须明确给出 `paper_number` 与 `question_id`。进度条目使用 `topic`、`status`（`taught` 或 `not_taught`）和 `evidence`，补录可加 `since`。有歧义时只问影响入账的具体缺项；未知进度留空，错因或辅助情况未知时用 `unknown`。
- 校验失败时保留原话，可修正 JSON 重试。同一事件重试相同事实返回 `already_applied`；已入账事件的事实确实记错时走更正。提示、讲解或重做后的表现用新的普通 `note` 和 `observations` 记录，保留原独立成绩。
- `mastery` 按可信的主考点关联展示作答表现与薄弱线索，主统计只用独立作答。辅助和未知情况分别展示，无分数的 `partial` 仅统计部分完成次数。同组同题取最近可评分成绩，每题等权计算平均得分率。独立可评分题不足三道时标为样本不足。`weakness --recommend` 只用独立作答生成成绩相关的选题条件。按得分率从低到高推荐，得分率相同时优先样本较多的考点，未给分的部分完成记录排在有分数的考点之后。样本不足三道仍可用于推荐并标明样本不足。选题时检查明确已授范围、历史和当前画像，出包仍走卷单检查与冻结流程。旧题缺当前画像时，历史事实仍可查询。
- `show` 省略 `--student` 时列出全部有记录的学生。`note` 和 `record` 使用已建档的规范姓名或已登记的精确别名。`record` 接受明确的卷号和题 ID，也支持 `--file results.json`（对象或数组）、`--file results.jsonl` 或 `--csv results.csv`（UTF-8 字段名）。批量必填 `student,paper_number,question_id,status`，可选 `score,max_score,error_reason,reviewed,assistance,error_type`。省略 `reviewed` 保留已有订正状态。重录不同事实须走更正。

### 错题照

每批照片使用一次 `note → ingest`，原样保存教师附言，并标明 AI 摘录与可取得的附件引用。

原题号不清时，用稳定的图中位置作为 `locator`，如「图2右上（原题号不清）」。

```sh
"$PY" tools/student_profile.py note --student "$NAME" --source photo --event-id "$BATCH_ID" \
  --text '【AI 照片摘录】图2第7题仅见斜面左端' --json
"$PY" tools/student_profile.py ingest --event "$BATCH_ID" --file photo.json --json
```

```json
{"schema_version":1,"student":"测试_小林","external_questions":[
  {"locator":"图2第7题","match_status":"uncertain","stem_summary":"斜面图被截断",
   "question_type":null,"concepts":[],"error_type":"unknown","error_reason":"作答步骤缺失",
   "evidence":"图2第7题仅见斜面左端"}
]}
```

- 确证同题及作答归属才写 `results`。已采用包用包号与整题题序，外卷用有据卷号与真实题 ID。无卷号可用能确指该次作答且补拍可复用的照片批次号。提示后表现沿用 `observations`。未命中或未核实的题用 `external_questions` 留存线索，`evidence` 引用 note 中的逐字片段。考点使用已登记的 `concept_id` 与 `primary` 或 `secondary`，缺据用空数组。题面、关键图和可核对解法齐全时才附 `4d-v2` 五分量预估，等级由工具计算。
- `ingest` 返回 `results` 与 `external_questions`；同一批次用原 `event_id` 重试时新增数均为零。`show` 和 `weakness` 展示照片线索，`show --json` 返回完整分组及匹配状态。

### 更正与数据转移

```sh
"$PY" tools/student_profile.py note --student "$NAME" --kind correction \
  --corrects-event "$ORIGINAL_EVENT_ID" --text "$CORRECTION_TEXT" --json
"$PY" tools/student_profile.py ingest --event "$CORRECTION_EVENT_ID" --file correction.json
"$PY" tools/student_profile.py export --student "$NAME" --out "$EXPORT_JSON"
"$PY" tools/student_profile.py import --file "$EXPORT_JSON"
```

更正 JSON 沿用 `results` 或 `progress`，每条指定目标键、完整旧值 `expected`、更正值及原话证据。成绩旧值包含 `score,max_score,status,error_reason,reviewed,error_type,assistance,recorded_at,event_id`，进度旧值包含 `status,since,event_id`。更正无来源事件的旧记录时省略 `--corrects-event`，按事实主键定位，`expected.event_id` 为 `null`。目标已被更新时返回 `CORRECTION_CONFLICT`。

导出使用新文件路径，包含档案、别名、进度、成绩、事件、用题历史、采用清单及旧档未决证据。Word、PDF 和素材随原交付目录保留。导入在目标题库运行，写前创建 SQLite 恢复点，冲突时列出差异并保留目标事实。日常新生流程无需导入。

### 旧档覆盖与迁移

普通建档的覆盖初始为 `unknown`。迁移登记来源后，存在未决时为 `partial`，全部登记来源处理完毕时为 `complete`。`--no-legacy-history` 仅确认尚未登记来源的 `unknown` 档案，原用题和成绩继续保留。以下命令仅用于实际存在旧档时。

```sh
"$PY" tools/student_profile.py migrate-history --source legacy.sqlite --dry-run \
  --report shards/history_migration/run_001
"$PY" tools/student_profile.py migrate-history --source legacy.sqlite --apply \
  --report shards/history_migration/run_001
"$PY" tools/student_profile.py migrate-history --source sources.json --mapping mapping.json --apply \
  --report shards/history_migration/run_002
```

- `--source` 接受旧 SQLite 或 JSON 清单，例如 `{"旧档-01":"legacy.sqlite"}`。清单路径相对于清单目录。直接传 SQLite 时用解析后绝对路径的 `file://` URI 作来源 ID，干跑输出可查到该 ID。改用清单重跑同一快照时沿用原 ID。不同快照使用不同 ID，避免把缺失的旧行当成已处理。
- 可选映射按来源 ID 提供。例如 `{"旧档-01":{"students":{"旧名":{"target":"规范姓名","evidence":"原档姓名更正记录"}},"questions":{"旧题号":{"target":"现库题 ID","evidence":"已核对原卷题面与现库题卡"}}}}`。两个映射集合都可省略。补映射重跑同一快照时保留此前使用的映射。自动题目核对依次使用稳定 ID、内容哈希、完整池号与原卷路径加题号或位置。最后一项仅用于唯一匹配的无图计算题，且须能从当前题卡完整还原与索引一致的纯文本。
- 干跑输出 JSON，正式导入每次使用新报告目录。建议放在已忽略的 `shards/history_migration/` 下。`report.json` 含来源 ID、路径、迁移输入 SHA-256、历史和成绩条数、各学生覆盖及未决原行和原因，同键冲突附目标原行。正式导入先写报告，再按原键迁入确定的用题与成绩。已有档案保留原字段，首次见到的规范姓名建最小档案。`students.history_report` 累计记录各来源的摘要和报告路径。SQLite 恢复点放在 `db/history_backups/`，每库每天一个，最多保留 30 个。
- 共享查询可调用 `from history_migration import history_coverage`。传入 SQLite 连接与规范姓名，返回 `status`、`unresolved_count`、`report` 和 `sources`。报告路径相对于项目根目录。每源摘要保留未决数与报告路径。旧库无覆盖列、无该生档案时均返回 `unknown`。JSON 版 `show` 的 `history_coverage` 使用同一结构。

## 增量入库

所有新题均先进入 `shards/` 下的独立隔离分片，补齐审定信息并预检通过后再发布到主库。按题源类型选择对应入口：

| 题源类型 | 拆题 / 准备入口 | 合并发布入口 |
|---|---|---|
| Word 试卷（`.docx`） | `tools/ingest_docx.py` | `tools/merge_cards.py` |
| 单栏文本 PDF | `tools/ingest_pdf.py`（先登记 [PDF 卷组模板](../config/pdf_sources.example.json)） | `tools/merge_cards.py` |
| 扫描件 / 纯图卷（视觉转卡） | `tools/prepare_vision_waves.py` | `tools/merge_vision_cards.py` |
| 已确认同题的扫描出处 | — | `tools/attach_scan_sources.py` |

视觉转卡在单次合并内按正文指纹核对同题答案，冲突组留待复核。完整的分片命令、审定文件（板块映射、`solution_blocks` 补解析、活动版本画像、视觉转卡 JSONL）格式及最小示例，见 [增量入库指南](ingest_guide.md)。
