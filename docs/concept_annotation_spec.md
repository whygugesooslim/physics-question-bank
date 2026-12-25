# 闭卷考点标注与验收

每轮使用同一版提示词和匹配版本的受控词表，只读任务 JSONL 中的题干、选项、小问、原卷解析与图片引用。旧标签和规则归并结果不进入任务。见 [标准提示词](../config/concept_annotation_prompt.txt) 和 [受控词表](../config/concepts.json)。

## 角色和作用范围

| 情况 | 角色与 scope |
|---|---|
| 选项直接考查的知识 | `primary`，包含错误选项中真正独立考查的知识。scope 使用对应的原选项字母，如 `A`、`B,D` |
| 小问直接考查的知识 | `primary`，scope 使用小问号，如 `1`、`2`。同角色跨小问可用 `1,2` |
| 只为完成该问而借用的规律、模型或方法 | `secondary` |
| 纯前置计算或测量工具 | `prereq` |

知识、模型和方法均可独立成为主项，数量不限。只考科学史归属或矢量、标量分类时，题面列举的定律或物理量本身不算主项。严禁把解题过程中顺带借用的常规规律、通用方法或铺垫模型升为 `primary`。`whole` 用于整题共享或没有对应边界的内容。同一 ID 在一道题中只写一条，角色按 `primary > secondary > prereq`，同角色覆盖多个选项或小问时合并 scope。非空的关联清单必须含 `primary`。证据应指向原解块（如 `[S0]`）、对应选项或小问。

`scope_status` 记录整题教学范围是否核全。所需章节均可逐项确定时填 `complete`，细标签缺失或主副项有分歧时也适用。只有缺关键图、缺原解等材料不足以确定所需章节时才填 `partial`。`vocab_gap` 单独记录词表缺词，两种状态均可填写。正式查询的 `strict` 只放行范围内的 `complete` 题。

`required_topics` 按 P1–P17 合并全题实际使用的板块，包括每个小问、每个独立考查知识的选项以及原解核实的前置规律。随章实验归所授章节，独立考查的实验技能归 P17。凡选项或小问确实考查多用电表或欧姆表的机械调零、欧姆调零、换挡、辨挡或表盘倍率读数，必须计入 P17，词表缺词时同样计入。单独考查量具对齐、移动刻度尺引起的误差、螺旋测微器读数或按仪表量程和分度读数时，也计入 P17。仅使用已给读数计算时，按实际所需章节处理。备用解法无需增加板块。合库只从本批通过校验且未被人工否决的 `concept` 关联补入 `curriculum_topic or topic_code`。数据库中已有的规则关联不参与补齐。查询仍检查题卡主板块、已存的 `concept` 关联及必需板块。

## 批量与合议

日常检索、组卷和学情统计都在本机运行。只有发起模型标注时，才会把所选题目的材料交给指定的命令行工具。下例用 `MODEL`、`MODEL_B`、`MODEL_C` 和 `JUDGE` 表示本机可用的模型名。单席标注只需 `MODEL`。合议时用三个 `--seat` 指定评审席，用 `--judge` 指定裁决席。席位格式为 `codex:模型名`、`agy:模型名` 或 `codebuddy:模型名`。

工具默认从 `PATH` 查找。可用 `PHYSICS_CODEX_BIN`、`PHYSICS_AGY_BIN` 或 `PHYSICS_CODEBUDDY_BIN` 指定对应可执行文件的路径。每个席位只重试原定模型，连续失败的任务会写入重试文件。

经常使用同一组模型时，可在本机 `config/annotation_local.json` 中保存默认值。`scan_model` 用于生产扫描，`seats` 和 `judge` 用于合议，命令行参数优先。该文件不纳入 Git，也不用填写密钥。

```json
{
  "scan_model": "模型A",
  "seats": ["codex:模型A", "agy:模型B", "codex:模型C"],
  "judge": "codex:裁决模型"
}
```

抽样时，`pilot` 和 `gold` 可重复传入 `--include-id 题号` 指定必选题。先用现有生成入口冻结任务，或将 `TASKS` 指向已有任务 JSONL。`gold` 生成单个 `tasks.jsonl`；`pilot`、`p1`、`p2` 按波生成 `wave_001/tasks.jsonl` 等。生产全扫入口见 [README](usage.md#生产考点扫描与分波合库)。

```sh
"$PY" tools/prepare_concept_waves.py --tier gold --output shards/concept_gold_new
TASKS=shards/concept_gold_new/tasks.jsonl
"$PY" tools/concept_jury.py annotate "$TASKS" --engine codex \
  --model "$MODEL" --batch-size 12 --workers 4 --output shards/annotations.jsonl \
  --retry-out shards/annotations_retry.jsonl
"$PY" tools/concept_jury.py jury "$TASKS" --output shards/jury.jsonl \
  --seat "codex:$MODEL" --seat "codex:$MODEL_B" --seat "codex:$MODEL_C" --judge "codex:$JUDGE"
```

验收时使用与参考集题号和输入哈希匹配的预测文件。新生成的 `--tier gold` 任务用于新抽样。完整包提供配套的参考集。自行建库时需标注自己的参考集，并按实际文件名修改命令。

```sh
PRED=shards/matched_predictions.jsonl  # 替换为实际预测文件
"$PY" tools/eval_concept_gate.py --gold tests/fixtures/concept_gold_v2.jsonl --pred "$PRED"
```

输出旁的 `.report.json` 记录词表和提示词摘要、已完成批次、耗时、失败原因及席位一致率。用同一配置和输出路径续跑。单批最多三次尝试，失败的原任务可用 retry 文件再次运行。陪审席各自独立，三份判断均有分歧时，由裁决席查看任务原解和三份证据。多数主项保留，需要裁决的主项以裁决意见补足。必需板块和缺口取并集，范围状态按三席多数决。词表缺口和主副项分歧独立处理。合议结果标记 `confidence=consensus`。

## 三层验收

范围或标注变更时使用以下口径回放。日常修改运行相关回归脚本；检索评分重建或定向检索功能变更时核对对应检索阈值。

| 层级 | 指标与口径 |
|---|---|
| 安全层，阻断 | 只读主库，在内存复制题目基础信息和词表，从空标注应用本次预测，再用 `query_bank.py` 的 `strict` 判定回放 P6、P11、未授独立实验（P1–P16）和跳过 P3 的自选进度。非法词和拒收均须为 0。回放评估预测本身，正式合库仍保留人工核定、否决及覆盖优先级保护，可用 `merge_concepts.py --dry-run` 单独查看实际写入保护。总计实际放行至少一次，且各场景零误放 |
| 主考层，阻断 | 有参考主项的题，命中任一参考主项即计整题命中，目标 ≥95%。按题号与 ID 统计的主项边精确率、召回率各 ≥85%。多标主项单独计数 |
| 角色层，报告 | 忽略角色的边级 F1 参考线为 0.85。单列同题同 ID 上 `primary→secondary` 与 `secondary→primary` 的次数 |

每个场景报告实际误放 / 实际放行，以及被挡的已核实合规题 / 已核实合规题，合计按「题目 × 场景」计数。预测获准且参考集确认有未授必需板块时计误放。已核实合规题须在参考集中标为 `complete`，且其必需板块均已授。已放行但参考范围尚未核全、且尚无已知超界的题单列。场景零放行时列出原因。报告另列核全题 / 已处理题，可用可选的 `challenge_allowed_topics` 复验单题进度。原 98% 章集合召回线及 1% 核全题漏章率在 `historical_reference` 中保留作对照。
