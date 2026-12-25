# 增量入库指南

本指南说明向主库新增题目的标准流程与输入格式。下文均在项目根目录运行，命令中的 `"$PY"` 在 macOS 下为 `.venv/bin/python`，Windows CMD 下替换为 `.venv\Scripts\python.exe`。

## 一、入库质量门禁

两个合并入口（`tools/merge_cards.py`、`tools/merge_vision_cards.py`）执行严格发布，满足以下全部条件的新题才写入正式库：

1. 状态为 `ready`，具备有效板块码（`P1`–`P17`，见 [taxonomy.json](../config/taxonomy.json)）。
2. 题干、标准答案、解析均非空且非占位文本。
3. 具备活动版本的完整、已评级整题画像。活动版本以主库 `bank_meta.active_rubric_version` 为准。
4. 命中现库同题时仅追加新出处、不重复建卡；同题答案冲突或信息待核的条目留在隔离分片，不覆盖现库。

不完整的新题留在隔离分片，`--allow-non-ready` 已移除。主库已有的不完整旧题可按情况使用 `merge_solutions.py` 补解析或视觉合并的 `--repair-formulas` 修复公式。旧命令中的 `--shard-only` 和 `--ready-only` 保留为兼容写法，不改变行为。

## 二、按题源类型执行

Word 导入默认按文档本身解析。若某个版本有已核实的星级图标或错位解析，可在本机 `config/docx_local.json` 中按文件名设置例外。`badges` 将内嵌图片名对应到星级。`delayed_solution` 仅在题池、前后题的年份、地区、题号和解析开头全部匹配时，将错位的解析归回前题。两项都可省略。

```json
{"示例题集.docx":{"badges":{"image7.jpeg":3},"delayed_solution":{"pool":"05","previous":[2024,"甲地","8"],"current":[2024,"乙地","9"],"prefix":"解析 示例文本"}}}
```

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

先将 [PDF 模板](../config/pdf_sources.example.json) 复制到 `config/pdf_sources.json`，在副本中登记已核对的单栏题面与答案配对卷组，再拆到隔离分片：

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
{"Q000000000000000000000001": "P11", "Q000000000000000000000002": "P7"}
```

### 2. 补解析（`--solutions`，JSONL）

每行一个 JSON 对象，遵循 [solution_style.json](../config/solution_style.json)（建议不超过 10 段、1,800 字符，按解题需要安排），公式用成对 `$...$` 且在 JSON 中转义反斜杠。**注意字段名为 `solution_blocks`**，`answer_matched` 仅在逐项核对标准答案确认一致时标 `true`：

```json
{"question_id":"Q000000000000000000000001","derived_answer":["B"],"solution_blocks":["由洛伦兹力提供向心力，有 $|q|vB=\\frac{mv^2}{r}$。","代入已知条件得 $r=\\frac{mv}{|q|B}$，故选 B。"],"answer_matched":true}
```

### 3. 整题四维画像（`--profiles`，JSONL）

下列示例采用活动版本 `4d-v2`，五项分值为 1、2、1、1、1，对应 `L4`。提交前以主库活动版本为准；批次中版本变化时按新版本重新准备。

每行一个 JSON 对象，依据 [taxonomy.json](../config/taxonomy.json) 填写：`info`、`insight`、`integration`、`reasoning_load`、`math_load` 为 `0–3` 整数；`context_role` 取 `functional`、`decorative` 或 `none`；`review_status` 取 `draft` 或 `reviewed`；`overall_level` 取 `L1`–`L5`；`facts`、`key_move`、`after_hint` 须为三条互异非空句子。`skill_tags` 须为标签字符串列表，可为空列表；`execution` 与 `derived_tags` 可省略，由合并工具自动派生：

```json
{"question_id":"Q000000000000000000000001","part_id":"","rubric_version":"4d-v2","review_status":"draft","info":1,"insight":2,"integration":1,"reasoning_load":1,"math_load":1,"context_role":"none","facts":"题干给出粒子电性、入射速度与匀强磁场方向。","key_move":"由左手定则判弯向并建立洛伦兹力提供向心力的关系。","after_hint":"代入半径表达式并比较各选项结果。","skill_tags":["洛伦兹力","圆周运动"],"overall_level":"L4"}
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
