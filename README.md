# 高中物理题库（Physics Question Bank）

面向高中物理一线教学与 AI 协作的**本地化智能题库、防超纲检索、双版排版组卷与学情闭环系统**。全部检索、核查、出卷与学情存储均在本机离线完成。

## 这个项目解决什么问题

一线物理教师日常备课和出卷，常常被几类重复劳动卡住：

- **找题慢、难度靠直觉**：题源分散在 Word、PDF 和扫描卷里，想找“重破题、少计算、带物理情境”的题往往要人工翻很久。
- **容易不小心超纲**：一道看似力学或电磁的题，某一小问隐含了尚未学到的动量、能量或复合场知识，课上发下去才发现学生做不了。
- **原题与变式题重复出**：同一母题换个卷名或微调数字再次出现，很难靠人工记住每个学生做过哪些同族题。
- **Word / PDF 双版排版耗时**：手动删答案、留作答空行、维护原生公式和物理插图容易错位或漏图。
- **错题与薄弱项难成闭环**：批改反馈和错题照片散落在聊天记录里，下次出巩固卷时很难精准接上。

本项目把这些问题收拢到一套本地工具链中：既可以直接通过命令行操作，也可以配合 `AGENTS.md` 交给 AI 助手用自然语言查题、核题、出卷和追踪学情。

### 内置示例库 vs 完整题库

为了让你克隆仓库后不用先下载几个 GB 的数据包就能体验完整流程，仓库内置了一套精简的高考真题示例库；日常教学则通过 GitHub Releases 安装完整数据包。两套库互相独立，题数不会叠加。

| 版本 | 题目内容 | 体积与获取方式 | 适用场景 |
| --- | --- | --- | --- |
| **内置示例库** | 2024 年高考物理真题 **279 道**（19 个考区/卷别） | 约 16.5 MB，随仓库自带 | 30 秒零门槛试用检索、防超纲筛选与双版导出 |
| **完整题库** | 17 个高中物理板块，共 **16,426 道**结构化题卡 | 约 2.68 GB，从 [Releases (`v2.0.0`)](https://github.com/whygugesooslim/physics-question-bank/releases/tag/v2.0.0) 安装两个数据包 | 日常刷题包、专题教案、广东模拟卷与个人学情追踪 |

---

## 核心能力一览

### 1. 结构化题库底座与多维画像
- **16,426 道结构化题卡**：涵盖真题、模拟卷与教辅题源，保留题干、小问、选项、标准答案、解析、出处与原生公式/插图附件。
- **离线全文与语义重排**：基于 SQLite FTS5 与中文二元组预切分构建本地旁路索引，支持用自然语言描述情境、模型或实验检索题目，无需联网或外部向量库。
- **题族（`family_id`）去重**：同一母题的不同卷源或轻微变式归入同一题族，检索和组卷时自动避开重复原题及同族变式。
- **`4d-v2` 四维难度画像**：从信息提取（`info`）、核心破题（`insight`）、关系整合（`integration`）和执行负荷（拆分为推理负荷 `reasoning_load` 与数学负荷 `math_load`）评估整题难度，可精准筛选“重破题、轻计算”等题型。
- **三维受控考点词表**：统一维护知识（`concept`）、模型（`model`）、方法（`method`）三个维度的受控词与别名映射（见 [config/concepts.json](config/concepts.json)）。

### 2. 防超纲门禁与口语教学进度检索
- **严格进度过滤**：支持按教材顺序进度（`--up-to`）或跳章已授集合（`--allowed-topic`）筛题，同时检查题目板块、已登记必需板块与考点关联，拦截超纲题。
- **口语教学阶段筛选**：支持 `--teaching`（主练目标）与 `--taught-through`（解题进度），直接理解如 `"出点牛二的题"`、`"刚学牛二"` 等一线教学表达，自动推断允许范围并排除未核实的待复核题。

### 3. 严谨的组卷、核查与双版排版导出
- **锁包—核查—出稿—采用闭环**：
  1. **草稿锁包**：通过 `pack_lock.json` 与 `cards/` 快照冻结题序、画像版本与图片素材，草稿阶段只读主库、不污染用题记录。
  2. **题目物理核查**：提供 `tools/question_qa.py`，支持导出待核题包、逐问核对题图/方向/共用条件/答案解析与必需知识并登记审定结果；检索、新锁与正式采用均会拦截已知错题或未决争议题。
  3. **双版 Word & PDF 一键排版**：同时导出可编辑 `.docx` 与可打印 `.pdf`。学生版自动隐藏答案、解析、难度标签与内部审计信息，仅在计算题下保留无框作答留白；内置插图与版式审计（`layout_audit.json`）防止漏图或答案图混入学生版；重印与切换支持原子替换与异常恢复保护。
  4. **正式采用记账**：收到明确确认后通过 `build_exam.py --adopt` 在同一事务中核验状态并写入用题历史。
- **三种教学交付模板**：
  - **日常刷题包**（`tools/build_exam.py --spec` / `--ids`）：按分组条件联合选题或手选题号。
  - **广东高考结构模拟卷**（`tools/build_exam.py --gd-mock`）：遵循 7 单选 + 3 多选 + 5 非选择的广东卷结构与三层模块配比校验，支持通用卷及绑定学生进度与避重的**个人广东模拟卷**。
  - **专题突破教案**（`tools/build_lesson.py`）：包含时间轴、基础要点、分模块课堂例题（含教学提示）与课后作业，输出学生全本与教师全本。

### 4. 本地学情闭环与错题照入账
- **隐私完全留在本地**：所有学生档案、已授进度、作答成绩、错题照摘录与导出工作稿均保存在本机，不上传云端，且由 `.gitignore` 忽略。
- **可追溯的学情入账**：通过 `student_profile.py` 建档，将教师自然语言批改反馈或错题照经 `note → ingest` 结构化入账，每条事实保留逐字原话证据（`evidence`），支持勘误更正与跨库导出导入。
- **薄弱点提取与强化推荐**：`mastery` 与 `weakness --recommend` 基于独立作答证据统计各主考点得分率，自动生成带已授范围和避重约束的强化练习方向。

### 5. 为 AI 助手协作设计
仓库提供完整的 [AGENTS.md](AGENTS.md) 协作规范，约定自然语言到 CLI 参数的映射、组卷硬约束、题目核查流程与学情入账口径。你可以直接把仓库交给 Codex、Antigravity、Claude Code 等 AI 助手，用自然语言下达需求（例如：“给某位刚学完牛二的同学出一套 6 道重破题、少计算的巩固练习，先查题核对再出双版草稿”）。

### 6. 增量入库与教学任务评测（可选）
- **多源增量入库**：支持 Word（`.docx`）、单栏文本 PDF 与扫描件视觉转卡三条流水线，经隔离分片预检、去重与发布门禁后合入主库（详见 [docs/ingest_guide.md](docs/ingest_guide.md)）。
- **真实教学任务评测**：提供匿名化的教学任务冻结与验收框架，用于回归验证检索、组卷与核查质量（详见 [docs/teaching_tasks.md](docs/teaching_tasks.md)）。

---

## 30 秒快速上手（内置 279 题示例）

### 1. 试一次防超纲检索与题族合并

安装 Git 和 Python 3.12，打开终端执行以下命令（Windows 可将 `python3.12` 换成 `py -3.12`）：

```sh
git clone https://github.com/whygugesooslim/physics-question-bank.git
cd physics-question-bank
python3.12 examples/demo.py
```

这一步**只使用 Python 标准库**，无需安装任何第三方依赖。示例会演示：
1. 从 2024 年全国卷和各地试卷中筛选 `P5`「万有引力与宇宙航行」`L2–L3` 的 16 道题；
2. 设定教学进度只学到 `P5`，自动排除另需机械能、动量或振动知识的 5 道超纲题；
3. 用两句口语分别语义检索“绕月飞行”和“卫星圆周运动”，每次取前 3 道，海南卷同一道题命中两次，按题族合并后保留 5 道。

你也可以直接用命令行自定义条件。加上 `--sample` 会始终读取 [内置示例库](examples/gaokao_sample/) 且不读取学生档案；去掉 `--sample` 则读取根目录的完整题库：

```sh
python3.12 tools/query_bank.py --sample --year 2024 --topic P5 --level L2-L3 --up-to P5 --limit 3
python3.12 tools/query_bank.py --sample --semantic "验证动量守恒的小球碰撞实验" --type 实验 --unique-family --limit 3
```

> 示例库取自完整库 `05` 真题池的 2024 年记录，包含全国甲、新课标、广东、北京等 19 个考区或卷别标记（280 条出处对应 279 道独立题目，不含模拟卷），每道题均包含答案、解析、教学范围、考点关联和 `4d-v2` 难度画像。

### 2. 导出学生版和答案版（Word + PDF）

如需导出可编辑 Word 和可打印 PDF，请先安装 [LibreOffice](https://www.libreoffice.org/download/download-libreoffice/)（仅检索时无需安装 LibreOffice 或字体）。若 LibreOffice 安装在自定义目录，可将环境变量 `SOFFICE_PATH` 设为 `soffice` 可执行文件的完整路径。

出卷使用系统字体，源码和两个数据包均不附带字体：

| 系统 | 中文字体准备 |
| --- | --- |
| **macOS** | 默认使用宋体（`Songti SC`）。如果系统缺少该字体，可在“字体册”中搜索并下载宋体。 |
| **Windows** | 默认使用宋体（`SimSun`）。如果缺少，安装简体中文补充字体，或在配置中将 `chinese_fallback` 改为已安装字体名（如 `Microsoft YaHei`）。 |
| **Linux** | 默认使用 `Noto Serif CJK SC`。Debian / Ubuntu 可运行 `sudo apt install fonts-noto-cjk fonts-liberation fonts-dejavu-extra` 安装中、西文与数学字体。 |

字体配置位于 [config/layout.json](config/layout.json) 的 `fonts` 字段（macOS 使用 `chinese_macos`、`latin_fallback`、`math_macos`；Windows 使用带 `_fallback` 的字段；Linux 使用 `chinese`、`latin`、`math`）。在多台电脑间协作编辑 Word 时，安装相同字体可减少换行和分页差异。

安装依赖、自检环境并导出双版示例卷：

**macOS / Linux**

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python tools/check_env.py
.venv/bin/python examples/demo.py --export 交付/高考示例
```

**Windows 命令提示符**

```bat
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe tools\check_env.py
.venv\Scripts\python.exe examples\demo.py --export 交付\高考示例
```

打开 `交付/高考示例/` 即可查看学生版与答案版的 `.docx` / `.pdf`、选题锁文件（`pack_lock.json`）和版式审计报告（`layout_audit.json`）。再次导出时请换一个空目录。如需手动指定题号导出，请参考 [选择题库](docs/usage.md#选择题库)。示例出卷只生成草稿，不登记用题记录。

---

## 安装完整题库（16,426 题）

本项目将**程序源码**与**完整题库数据包**分开分发：
- 当前源码版本为 **`v2.1.0`**；
- 完整题库数据包直接沿用 GitHub Releases 中 [**v2.0.0 下载页**](https://github.com/whygugesooslim/physics-question-bank/releases/tag/v2.0.0) 的 `physics-bank-01.zip`、`physics-bank-02.zip` 和 `SHA256SUMS.txt`（共约 2.68 GB；GitHub 自动生成的 Source code 归档仅含源码和示例库，不含完整题库）。

### 1. 下载与校验

将上述三个文件下载到**仓库目录的上一层**（与 `physics-question-bank/` 同级），建议先校验文件完整性：

```sh
# 在存放两个 ZIP 与 SHA256SUMS.txt 的目录执行
# macOS
shasum -a 256 -c SHA256SUMS.txt
# Linux
sha256sum -c SHA256SUMS.txt
```

Windows PowerShell 可用 `Get-FileHash physics-bank-01.zip, physics-bank-02.zip -Algorithm SHA256` 对照 `SHA256SUMS.txt` 中的校验值。

### 2. 解压到仓库根目录

进入 `physics-question-bank/` 仓库根目录，按**先第二包、再第一包**的顺序解压，以保留第一包中的新版 `题库权利声明.txt`：

```sh
python3.12 -m zipfile -e ../physics-bank-02.zip .
python3.12 -m zipfile -e ../physics-bank-01.zip .
```

> 如果使用图形解压工具，请确保解压后的 `db/`、`cards/` 与 `tools/` 位于同一目录层级，并选择合并文件夹。

### 3. 验证安装与体验完整库

```sh
git status --short
python3.12 tools/query_bank.py --limit 1
```

- `git status --short` 应**无输出**（`db/` 和 `cards/` 已由 `.gitignore` 忽略）；
- 检索输出应显示「**共命中 16426 题**」。

完整库开箱即用，无需再次初始化数据库，已附带 `4d-v2` 难度画像与离线语义索引，学生档案和历史记录初始为空。以下为几条常用查询示例：

```sh
# 按板块和难度查询
python3.12 tools/query_bank.py --topic P11 --level L2 --limit 2

# 按口语教学目标与已授阶段防超纲筛选（输出推断依据与待复核统计）
python3.12 tools/query_bank.py --teaching "出点牛二的题" --taught-through "刚学牛二" --json --with-meta --limit 3

# 离线语义检索 + 进度过滤 + 题族去重
python3.12 tools/query_bank.py --semantic "碰撞后粘在一起，求机械能损失" --up-to P7 --level L2-L4 --type 计算 --unique-family --limit 3

# 查询广东高考原卷整题（需按模板配置本地卷名）
python3.12 tools/gd_originals.py --year 2025
```

### 升级与老用户迁移提示

- **日常仅更新程序代码**：在仓库根目录执行 `git pull --ff-only` 即可。根目录的本地数据库、题卡、校准集、广东原卷配置和教学工作稿均由 Git 忽略，**更新代码不会覆盖你的本地题库与学情记录**。
- **已有旧版教学记录、需要更新数据包的用户**：请保留原目录，在新目录重新克隆并安装同一版本的两个数据包，再按 [学情转移说明](docs/usage.md#更正与数据转移) 逐个导出并导入学生档案。历史试卷、作业照片和自行入库的试题仍保留在原目录。

---

## 目录结构与文档导航

### 仓库结构

```text
physics-question-bank/
├── AGENTS.md                 # AI 助手协作规范、口语检索映射与组卷/入库红线
├── README.md                 # 项目总览与快速上手指南（本文件）
├── LICENSE                   # 个人非商业使用许可 1.0
├── requirements.txt          # 导出 Word/PDF 与 PDF 解析依赖
├── config/                   # 17 板块定义、受控考点词表、难度量规、版式与模拟卷结构配置
├── docs/                     # 命令手册、增量入库指南、考点标注验收与教学任务评测文档
├── examples/
│   ├── demo.py               # 零依赖快速体验与双版导出脚本
│   └── gaokao_sample/        # 内置 2024 年高考真题示例库（279 题，只读）
├── tools/                    # 检索、核查、组卷、教案、学情、索引构建与增量入库 CLI 工具
├── tests/                    # 回归测试套件（run_all.py）与完整库审计脚本（audit.py）
├── db/                       # [安装完整包后生成，Git 忽略] SQLite 主库与离线语义索引
├── cards/                    # [安装完整包后生成，Git 忽略] 16,426 道结构化题卡与公式/插图附件
└── 交付/                     # [出卷时生成，Git 忽略] 按学生与卷次归档的双版 Word/PDF 与锁包
```

### 文档与核心配置导航

| 文档 / 配置 | 说明 |
| --- | --- |
| [docs/usage.md](docs/usage.md) | 完整命令手册：[检索参数](docs/usage.md#检索参数) · [日常刷题包](docs/usage.md#日常刷题包) · [广东模拟卷与专题教案](docs/usage.md#广东模拟卷与专题教案) · [学生学情](docs/usage.md#学生学情) · [错题照](docs/usage.md#错题照) · [更正与数据转移](docs/usage.md#更正与数据转移) |
| [AGENTS.md](AGENTS.md) | AI 助手接入规范：口语需求参数映射、组卷与题目核查流程、学情与入库门禁 |
| [docs/ingest_guide.md](docs/ingest_guide.md) | 增量入库指南：Word（DOCX）、单栏文本 PDF 与扫描件视觉转卡流水线 |
| [docs/concept_annotation_spec.md](docs/concept_annotation_spec.md) | 三维受控考点闭卷标注、批量合议与三层验收口径 |
| [docs/teaching_tasks.md](docs/teaching_tasks.md) | 真实教学任务匿名评测框架与虚构样例 |
| [config/taxonomy.json](config/taxonomy.json) | 高中物理 17 板块编码（`P1`–`P17`）与章节顺序 |
| [config/profile_v2_rubric.md](config/profile_v2_rubric.md) | `4d-v2` 四维难度画像评分量规 |
| [config/concepts.json](config/concepts.json) | 受控考点、物理模型与解题方法词表 |
| [config/layout.json](config/layout.json) / [config/paper_structure.json](config/paper_structure.json) | 统一排版参数（字体/行距/留白/卷头）与广东模拟卷结构校验配置 |

---

## 进阶使用与维护

- **验证安装与回归测试**：使用虚拟环境运行 `.venv/bin/python tests/run_all.py`（需要 LibreOffice，无需安装完整库）。已安装完整数据包时，可继续运行 `.venv/bin/python tests/audit.py --expected-count 16426` 核验题库完整性。
- **从零新建空白题库**：在独立的新克隆中安装好依赖后，运行 `.venv/bin/python tools/init_db.py` 初始化空库，再按 [增量入库指南](docs/ingest_guide.md) 导入自有题目。[PDF 题源模板](config/pdf_sources.example.json) 与 [广东原卷模板](config/gd_originals.example.json) 可复制后去掉 `.example` 后缀按需填写。若主动调用外部模型进行标注或视觉转卡，请先自行核对将要发送的资料。
- **重建内置高考示例库**：在已安装纯数据包的仓库中运行 `tools/export_sample_bank.py --year 2024`（仅取指定年份的 `05` 真题池，按题 ID 去重，保留出处与插图，重建语义索引并校验 20 MB 上限）；独立校验运行 `tools/export_sample_bank.py --check --year 2024`。
- **校验与发布完整数据包**：仅在题库数据变动后运行 `python3.12 tools/check_data_packs.py <两个ZIP所在目录>`，检查包内路径、文件完整性与 Git 冲突，并自动生成 `SHA256SUMS.txt`。日常代码迭代只需提交和推送源码。

---

## 版权与使用许可

本系统的原创代码、检索与组卷规则的具体实现、项目文档及自编示例由项目作者及相应贡献者享有著作权，适用 [高中物理题库系统个人非商业使用许可 1.0](LICENSE)。**个人可免费使用、修改和分享源码，用于学习、研究、备课和非商业教学，禁止任何形式的商业使用。** 分享源码或修改版时，须保留原有署名、版权声明和许可全文，并注明修改内容。

内置真题和完整题库中收录的第三方试题、答案、解析、图表及插图，其著作权归原作者或其他合法权利人所有。本项目许可不涵盖这些第三方资料，亦不授予其使用或再分发权利。第三方软件适用各自的许可条款。
