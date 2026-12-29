# 增量入库指南

本指南说明向主库新增题目的标准流程与输入格式。下文均在项目根目录运行，命令中的 `"$PY"` 在 macOS 下为 `.venv/bin/python`，Windows CMD 下替换为 `.venv\Scripts\python.exe`。

## 一、入库质量门禁

两个合并入口（`tools/merge_cards.py`、`tools/merge_vision_cards.py`）执行严格发布，满足以下全部条件的新题才写入正式库：

1. 状态为 `ready`，具备有效板块码（`P1`–`P17`，见 [taxonomy.json](../config/taxonomy.json)）。
2. 题干（含实际小问和选项）、标准答案、解析均须有实质内容。公式、插图和独立成题的小问可以构成题面。“待补”“待核”“见原卷评分解答”等占位内容须补齐，旧题补解析也执行这一检查。
3. 具备活动版本的完整、已评级整题画像。活动版本以主库 `bank_meta.active_rubric_version` 为准。
4. 命中现库同题时仅追加新出处、不重复建卡；同题答案冲突或信息待核的条目留在隔离分片，不覆盖现库。

不完整的新题留在隔离分片，`--allow-non-ready` 已移除。主库已有的不完整旧题可按情况使用 `merge_solutions.py` 补解析或视觉合并的 `--repair-formulas` 修复公式。旧命令中的 `--shard-only` 和 `--ready-only` 保留为兼容写法，不改变行为。

根式用花括号标明覆盖范围，例如 JSON 字符串 `"$\\sqrt[3]{\\frac{GM T^2}{4\\pi^2}}$"`。视觉转卡和补写解析会核对转换前后的根号、根指数数量。Word、文本 PDF 分片和旧题补解析也检查原生公式。被开方数缺失、只剩左括号或末尾带等号，分式缺项，或公式中仍印有 `\\cdot` 等命令时，返回 `needs_review`。对照原卷核准根号横线和分数线覆盖范围、单位符号及指数，再重新提交。MathType 转换产生同类异常时保留可用的原预览图供核对。

补写解析时，用花括号把上下标与后面的字母分开，例如 `"$v^{2}t$"`、`"$v_{0}t$"`。单位和正体下标在 JSON 中写成 `"$\\mathrm{m^{2}/s^{2}}$"`、`"$E_{\\mathrm{pm}}$"`。若入库和出稿两次转换的上下标内容不同，须改清范围后再提交。

Word 导入会把 `m/s²` 末尾误随数字升高的句点移回正文，保留原标点。句点后又有逗号、作图答案图前有孤立反斜线，或根号内右括号单独作幂底又紧接另一幂时，退回复核。核对原图和解题依据后再改，程序不会推断应补哪个运算符。

Word 或文本 PDF 发布中断后，可用原分片和相同参数重新预检。主库尚未登记、题卡和全部引用素材与本次发布完全一致的目录可原样复用。目录有多余文件、缺件或内容不符时，预检和正式发布都会停止，保留原目录供核对。

## 二、按题源类型执行

### 1. Word 试卷（DOCX）

先拆到 `shards/` 下新建的隔离分片目录。`--pool 04` 用于日常/模拟试卷，`--pool 05` 用于十年真题；有独立答案文档时加 `--answer-file`，统一板块或批量板块映射可传 `--topic` / `--topic-map`：

```sh
"$PY" tools/ingest_docx.py --pool 04 --source-root "$SOURCE_ROOT" \
  --shard shards/new_batch --allow-pending-topics "$WORD_FILE"
```

先只读预检，按需补齐板块、解析和画像文件后再次预检，确认无误再去掉 `--preview` 发布：

```sh
"$PY" tools/merge_cards.py --preview shards/new_batch
"$PY" tools/merge_cards.py --preview shards/new_batch \
  --topics "$TOPICS" --solutions "$SOLUTIONS" --profiles "$PROFILES"
"$PY" tools/merge_cards.py shards/new_batch \
  --topics "$TOPICS" --solutions "$SOLUTIONS" --profiles "$PROFILES"
```

Word 和文本 PDF 预检发现题面提到插图却无图无表，或非选择题疑似把选项混进题干时，会返回 `needs_review`。对照原卷核查浮动图是否挂在相邻题或答案段、题面是否已有文字替代、选项边界与题型是否正确。检索用的 `has_images` 只统计学生可见的题干、小问和各级选项中的插图，含表格内插图。答案、解析、存档原图和 OLE 公式预览均不计入。

### 2. 文本 PDF

先复制 [pdf_sources.example.json](../config/pdf_sources.example.json) 为 `config/pdf_sources.json`，登记已核对的单栏题面与答案配对卷组，再拆到隔离分片：

```sh
"$PY" tools/ingest_pdf.py "$SOURCE_ROOT" --group "$PDF_GROUP" --shard shards/new_pdf_batch
```

后续同样通过 `tools/merge_cards.py` 预检与发布。公式、图表或答案转写未通过核对的题留在分片，复杂版面或扫描页改走下方“扫描件视觉转卡”。

### 3. 扫描件视觉转卡（原“方式 B”）

适用于整页扫描 PDF、纯图 Word 或公式难以直接提取的试卷。先准备本批清单 `$MANIFEST`（含 `records` 数组的 JSON，每条指定 `id`、`pool`、`number`、`topic`、`qtype`、`status: "可直接出卷"`、`question_images`、`solution_images`；原图数组元素为 `{"path": "相对图根路径.png"}`），再生成任务并合并：

```sh
"$PY" tools/prepare_vision_waves.py --manifest "$MANIFEST" --image-root "$IMAGE_ROOT" --output shards/new_vision
"$PY" tools/merge_vision_cards.py --manifest "$MANIFEST" --image-root "$IMAGE_ROOT" "$VISION_JSONL"
```

同批多份 JSONL 可在一次合并命令中依次传入。工具先按正文指纹归组，核对不同素材 ID 的已核验答案及现库已发布同题。答案冲突、无法确认一致或题型不符时，该组返回 `needs_review`，保留现库题卡和出处。即使一份转录缺少画像，其通过转录核验的答案也参与比对。

核对一致时，新题优先用有合格整题画像的记录发布，其余合格来源仅追加出处。已有可用父题时沿用父题画像。`--repair-formulas` 修复仍须提交合格画像，同题核对通过后才处理出处迁移。

多批或大批量任务可配合 `--chunk-size` 分波；已确认命中现库同题的扫描素材，可用下式直接挂接出处而不改现库题卡：

```sh
"$PY" tools/attach_scan_sources.py --manifest "$MANIFEST" --audit "$AUDIT"
```

## 三、审定文件格式与最小示例

### 1. 板块映射（`--topics`，JSON 对象）

键为题卡 ID，值为 [taxonomy.json](../config/taxonomy.json) 中的主板块码 `P1`–`P17`：

```json
{"Q010a4ed680babd7547dc5d73": "P11", "Q25fcbeefdb2d67e0fada567f": "P7"}
```

### 2. 补解析（`--solutions`，JSONL）

每行一个 JSON 对象，遵循 [solution_style.json](../config/solution_style.json)（建议不超过 10 段、1,800 字符，按解题需要安排），公式用成对 `$...$` 且在 JSON 中转义反斜杠。**注意字段名为 `solution_blocks`**，`answer_matched` 仅在逐项核对标准答案确认一致时标 `true`：

```json
{"question_id":"Q010a4ed680babd7547dc5d73","derived_answer":["B"],"solution_blocks":["由洛伦兹力提供向心力，有 $|q|vB=\\frac{mv^2}{r}$。","代入已知条件得 $r=\\frac{mv}{|q|B}$，故选 B。"],"answer_matched":true}
```

### 3. 整题四维画像（`--profiles`，JSONL）

下列示例采用活动版本 `4d-v2`，五项分值为 1、2、1、1、1，对应 `L4`。提交前以主库活动版本为准；批次中版本变化时按新版本重新准备。

每行一个 JSON 对象，依据 [taxonomy.json](../config/taxonomy.json) 填写：`info`、`insight`、`integration`、`reasoning_load`、`math_load` 为 `0–3` 整数；`context_role` 取 `functional`、`decorative` 或 `none`；`review_status` 取 `draft` 或 `reviewed`；`overall_level` 取 `L1`–`L5`；`facts`、`key_move`、`after_hint` 须为三条互异非空句子。`skill_tags` 须为标签字符串列表，可为空列表；`execution` 与 `derived_tags` 可省略，由合并工具自动派生：

```json
{"question_id":"Q010a4ed680babd7547dc5d73","part_id":"","rubric_version":"4d-v2","review_status":"draft","info":1,"insight":2,"integration":1,"reasoning_load":1,"math_load":1,"context_role":"none","facts":"题干给出粒子电性、入射速度与匀强磁场方向。","key_move":"由左手定则判弯向并建立洛伦兹力提供向心力的关系。","after_hint":"代入半径表达式并比较各选项结果。","skill_tags":["洛伦兹力","圆周运动"],"overall_level":"L4"}
```

### 4. 视觉转卡记录（`merge_vision_cards.py`，JSONL）

每行对应清单中的一条素材 `source_asset_id`。无选项或无小问时传空数组 `[]`；视觉记录中的 `profile` 省略 `question_id`（合并器从正文指纹生成）；核对通过时 `confidence`、`answer_verified`、`needs_review_reason` 固定为 `"high"`、`true`、`""`：

```json
{"source_asset_id":"BATCH-001-p01-q01","topic_code":"P11","question_type":"单选","stem_paragraphs":["如图所示，带电粒子垂直进入匀强磁场……"],"options":[{"label":"A","paragraphs":["选项A"]},{"label":"B","paragraphs":["选项B"]},{"label":"C","paragraphs":["选项C"]},{"label":"D","paragraphs":["选项D"]}],"parts":[],"answer_paragraphs":["B"],"solution_paragraphs":["由 $|q|vB=\\frac{mv^2}{r}$ 可得……"],"figure_crops":[{"source":"question","image_index":0,"target":"stem","bbox":[180,220,820,640]}],"confidence":"high","answer_verified":true,"needs_review_reason":"","profile":{"part_id":"","rubric_version":"4d-v2","review_status":"draft","info":1,"insight":2,"integration":1,"reasoning_load":1,"math_load":1,"context_role":"none","facts":"题图给出粒子入射方向与磁场边界。","key_move":"确定轨迹圆心并关联几何半径。","after_hint":"由半径公式求出对应速率。","skill_tags":["有界磁场"],"overall_level":"L4"}}
```

插图裁剪 `figure_crops` 说明：
- `source` 为 `question`（目标 `stem` 或 `option_A` 等顶层选项）或 `solution`（目标 `solution`）。
- `image_index` 为该题对应原图数组中的 0 基下标。
- `bbox` 为相对单题原图左上角的 0–1000 整数 `[x0, y0, x1, y1]`，裁剪须完整保留坐标轴、单位、箭头和标注；纯公式转为内联 `$...$` 文本，不作插图裁剪。
