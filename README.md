# 高中物理题库（Physics Question Bank）

一套给高中物理老师（以及 AI 助手）用的**本地题库、防超纲找题、一键出双版试卷和学生错题追踪工具**。所有查题、审题、排版出卷和学情记录都在你自己的电脑上离线完成，不上传任何学生数据。

## 这个项目在解决什么问题？

高中物理老师平时备课、出卷，经常被几件琐碎又费时间的事卡住：

- **找题全靠翻文件夹**：题目散落在各种 Word、PDF 和扫描卷里，想找几道“需要动脑筋找切入点、但数学计算不繁琐、最好贴近生活场景”的题，往往要翻半天。
- **一不小心就出超纲了**：一道题表面上是力学或电磁题，结果最后一小问偷偷用到了还没学的动量、能量或复合场知识，发给学生才发现根本做不了。
- **原题和“换壳题”反复撞车**：同一道经典母题换了份试卷名字、改了两个数字又出现，靠人脑很难记住每个学生之前做过哪些类似题。
- **学生版/答案版排版太耗精力**：手动删答案、留空白答题区、调公式大小、防漏图，一套卷子光排版就要折腾很久。
- **错题和薄弱点接不上**：平时批改的反馈、学生拍来的错题照片散在聊天记录里，下次出巩固练习时很难精准对上号。

这个项目把上面一整套备课流程做成了本地命令行工具：你可以自己敲命令用，也可以把仓库直接交给 AI 助手（如 Codex、Antigravity、Claude Code 等），用大白话让它帮你找题、把关、排版和记错题。

### 先用内置的 279 道真题体验，满意再装 16,426 题完整库

为了让你克隆仓库后不用先下载 2 个多 GB 的文件就能体验完整功能，仓库自带了一套精简的 2024 年高考真题示例库；日常教学再从 GitHub Releases 下载完整题库数据包即可。两套库互相独立，题目数量不会混在一起。

| 版本 | 包含内容 | 大小与获取方式 | 适合用来做什么 |
| --- | --- | --- | --- |
| **内置示例库** | 2024 年高考物理真题 **279 道**（覆盖 19 个考区/卷别） | 约 16.5 MB，克隆仓库自带 | 30 秒体验找题、自动防超纲、同题去重和导出双版试卷 |
| **完整题库** | 高中物理全部 17 个章节板块，共 **16,426 道**题 | 约 2.68 GB，从 [Releases (`v2.0.0`)](https://github.com/whygugesooslim/physics-question-bank/releases/tag/v2.0.0) 下载两个压缩包 | 日常刷题包、专题教案、广东模拟卷与学生个人学情管理 |

---

## 核心功能一览

### 1. 整理好的 16,426 道结构化题库，怎么搜都顺手
- **完整保留原题细节**：每道题都拆分成结构化卡片，保留题干、小问、选项、标准答案、解析、试卷出处，以及原生的公式和物理插图。
- **用大白话就能离线搜题**：不用记复杂的关键词，直接输入“嫦娥六号绕月飞行”“小球碰撞测动量守恒”这样的自然描述就能离线搜到相关题目（底层使用 SQLite 本地全文索引，无需联网或外部服务）。
- **自动识别“换壳题”并去重**：同一道母题在不同试卷里的改编版本或轻微变式，系统会归为同一组（`family_id`），找题和组卷时自动避开重复原题及换壳变式。
- **按“思维量”和“计算量”拆解难度**：不止给一个笼统的“难/中/易”，而是从 4 个直观维度打分（`4d-v2`）——**读题提取信息难不难**（`info`）、**找到解题切入点难不难**（`insight`）、**需要串联几个知识点**（`integration`）、**推理和数学计算有多繁琐**（`reasoning_load` / `math_load`），方便精准挑出“重思路、少计算”的好题。
- **统一的考点、模型与方法标签**：把高中物理的知识考点、常见物理模型和解题方法整理成标准标签表（见 [config/concepts.json](config/concepts.json)），查“传送带”“板块模型”“等效法”都能精准命中。

### 2. 自动防超纲，听得懂老师平时的进度说法
- **按教学进度严格筛题**：可以按教材顺序指定“目前学到哪一章”（`--up-to`），也可以针对跳章教学指定“已经学过哪几章”（`--allowed-topic`）。系统不仅看题目所属章节，还会检查解题实际用到的隐含知识，把超纲题挡在外面。
- **直接用平时备课的口语筛选，还能精确到章内小节**：支持 `--teaching`（想练什么）、`--taught-through`（刚学到哪）和 `--teaching-scope`（限定章内阶段上限或排除指定考点），直接写 `"出点牛二的题"`、`"刚学牛二"` 就能自动推算合适范围，同时过滤掉还没核实清楚范围的题目。

### 3. 从选草稿、把关审题到导出双版 Word / PDF
整个出卷流程设计成清晰可控的四步，避免手滑弄乱记录：

1. **先出草稿，不污染正式记录**：选定题目后会先生成一份只读草稿目录，把题序、当前难度标签和图片快照固定在 `pack_lock.json` 与 `cards/` 中，不满意可以随时换题重来。
2. **出卷前做物理把关与选题提醒**：内置审题工具 `tools/question_qa.py`，可以逐题核对题图方向、共用条件、答案解析有没有硬伤，并记录审定结论（支持独立备份和换库恢复 `backup` / `restore`）；已知错题或有争议的题在后续找题、组卷和定稿时都会被自动拦下。选完草稿还会自动提示相似题、题干里直接泄露出解法名称或计算步数偏多的情况，并支持两稿一键对比（`--compare`）。
3. **一键导出学生版和答案版（Word + PDF）**：同时生成可继续微调的 `.docx` 和可直接打印的 `.pdf`。双版默认在题头显示题目出处（需要隐藏时支持 `"show_source": false` 或 `--hide-source`）；学生版自动隐藏答案、解析、难度标签和内部标记，只在计算题下面留出干净的作答空白；导出时还会自动检查有没有漏图、或者不小心把答案图放进学生版（结果写入 `layout_audit.json`），文件替换也带有防损坏保护。
4. **确认定稿再记账**：老师确认采用这套卷子后，执行 `build_exam.py --adopt` 正式登记到用题历史里，下次给同一位学生出题就会自动避开这些题。

支持 **3 种常见教学稿件**：
- **日常刷题包**（`tools/build_exam.py --spec` / `--ids`）：按分组条件自动选题，或自己指定题号组卷。
- **广东高考结构模拟卷**（`tools/build_exam.py --gd-mock`）：按广东卷“7 单选 + 3 多选 + 5 非选择”的题型和模块分值比例校验，既能出通用卷，也能绑定具体学生进度和做题历史的**个人定制模拟卷**。
- **专题突破教案**（`tools/build_lesson.py`）：包含时间安排、基础要点、分模块课堂例题（附教学提示）和课后作业，同时输出学生讲义与教师讲义。

### 4. 本地学生学情与错题照闭环
- **所有隐私只留在你自己电脑里**：学生档案、学习进度、每次测验成绩、错题照片和导出的试卷都在本地保存，不上传任何服务器，也已经被 `.gitignore` 自动排除，不会误推到 Git。
- **批改反馈和错题照都能记进档案**：用 `student_profile.py` 建档后，可以把老师平时写的批改评语，或者学生拍来的错题照片整理入账（`note → ingest`），每条记录都保留原始凭据，支持事后更正，也支持在不同电脑间导出导入。
- **按薄弱点推荐巩固练习**：`mastery` 和 `weakness --recommend` 会根据学生独立作答的真实表现，找出丢分多的核心考点，直接给出不超纲、不重复原题的强化练习建议。

### 5. 开箱即用的 AI 助手协作模式
仓库根目录的 [AGENTS.md](AGENTS.md) 已经把“大白话需求怎么转成检索参数”“出卷有哪些红线”“怎么审题和记错题”写得清清楚楚。你只需把项目打开交给 Codex、Antigravity、Claude Code 等 AI 助手，直接说人话就行——例如：“给这位刚学完牛顿第二定律的同学出 6 道重思路、少计算的巩固题，先帮我检查一遍有没有错题或超纲，再出学生版和答案版草稿”。

### 6. 自己补充新题 & 测试出卷效果（可选）
- **持续扩充自己的题库**：支持导入 Word（`.docx`）、单栏文本 PDF 和拍照/扫描卷，先在临时目录里自动去重和检查质量，通过后再合进正式题库（详见 [docs/ingest_guide.md](docs/ingest_guide.md)）。
- **用脱敏需求做效果验收**：如果你改了筛选规则或想测试不同模型/流程的出卷质量，可以用 `docs/teaching_tasks.md` 里的匿名任务测试框架做对比复核。

---

## 30 秒快速上手（内置 279 题示例）

### 1. 试一次自动防超纲找题与同题去重

先装好 Git 和 Python 3.12，在终端里运行下面三行命令（Windows 把 `python3.12` 换成 `py -3.12`）：

```sh
git clone https://github.com/whygugesooslim/physics-question-bank.git
cd physics-question-bank
python3.12 examples/demo.py
```

这一步**只用 Python 自带的标准库**，不用装任何第三方包。运行后会依次演示：
1. 从 2024 年全国卷及各地高考真题里，筛选 `P5`「万有引力与宇宙航行」中等难度（`L2–L3`）的 16 道题；
2. 假设学生目前只学到 `P5`，自动剔除 5 道还用到机械能、动量或振动的超纲题，剩下 11 道；
3. 用两句大白话分别搜索“绕月飞行”和“卫星圆周运动”，各取前 3 道，其中海南卷有一道题被搜到两次，按同题自动合并后保留 5 道。

你也可以直接用命令行换条件试试。带上 `--sample` 会固定读 [内置示例库](examples/gaokao_sample/)（不读任何学生档案）；去掉 `--sample` 则读根目录的完整题库：

```sh
python3.12 tools/query_bank.py --sample --year 2024 --topic P5 --level L2-L3 --up-to P5 --limit 3
python3.12 tools/query_bank.py --sample --semantic "验证动量守恒的小球碰撞实验" --type 实验 --unique-family --limit 3
```

> 内置示例库整理自 2024 年高考物理真题，涵盖全国甲、新课标、广东、北京等 19 个考区或卷别（280 条试卷出处对应 279 道独立题目，不含模拟卷），每道题都自带答案、解析、教学范围、考点标签和四维难度评分。

### 2. 导出学生版和答案版（Word + PDF）

如果只想搜题，不需要装 LibreOffice 或字体；如果要一键导出可编辑的 Word 和可打印的 PDF，请先安装 [LibreOffice](https://www.libreoffice.org/download/download-libreoffice/)。若 LibreOffice 装在自定义路径，把环境变量 `SOFFICE_PATH` 指向 `soffice` 可执行文件即可。

排版直接使用系统自带字体，仓库和数据包不附带字体文件：

| 系统 | 中文字体准备 |
| --- | --- |
| **macOS** | 默认使用宋体（`Songti SC`）。若系统缺少，在“字体册”里搜索下载宋体即可。 |
| **Windows** | 默认使用宋体（`SimSun`）。若缺少，可安装简体中文补充字体，或在配置里把 `chinese_fallback` 改成已装字体（如 `Microsoft YaHei`）。 |
| **Linux** | 默认使用 `Noto Serif CJK SC`。Debian / Ubuntu 可运行 `sudo apt install fonts-noto-cjk fonts-liberation fonts-dejavu-extra` 一次装齐中英文和数学字体。 |

字体配置都在 [config/layout.json](config/layout.json) 的 `fonts` 字段里（macOS 用 `chinese_macos`、`latin_fallback`、`math_macos`；Windows 用带 `_fallback` 的字段；Linux 用 `chinese`、`latin`、`math`）。多台电脑协作改 Word 时装同一套字体，能尽量避免换页跑版。

安装 Python 依赖、自检环境并导出一套示例双版卷：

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

运行完打开 `交付/高考示例/`，就能看到学生版和答案版的 `.docx` / `.pdf`、固定题序的 `pack_lock.json` 和排版检查报告 `layout_audit.json`。再次导出时换一个新的空目录即可。想手动挑题号出卷，可以看 [选择题库](docs/usage.md#选择题库)。示例出卷只生成草稿，不会记入任何正式用题历史。

---

## 安装完整题库（16,426 题）

为了避免 Git 仓库过大，本项目把**程序代码**和**完整题库数据包**分开发布：
- 当前最新源码版本为 **`v2.2.0`**；
- 完整题库数据包直接沿用 GitHub Releases 中 [**v2.0.0 下载页**](https://github.com/whygugesooslim/physics-question-bank/releases/tag/v2.0.0) 的 `physics-bank-01.zip`、`physics-bank-02.zip` 和 `SHA256SUMS.txt`（共约 2.68 GB；页面底部 GitHub 自动打包的 Source code 只含代码和 279 题示例，不含完整题库）。

### 1. 下载并核对文件完整性

把上述三个文件下载到**仓库文件夹的上一级目录**（和 `physics-question-bank/` 放在一起），建议先核对一下哈希值，确认下载没有损坏：

```sh
# 在存放两个 ZIP 和 SHA256SUMS.txt 的目录执行
# macOS
shasum -a 256 -c SHA256SUMS.txt
# Linux
sha256sum -c SHA256SUMS.txt
```

Windows PowerShell 可以用 `Get-FileHash physics-bank-01.zip, physics-bank-02.zip -Algorithm SHA256` 对照 `SHA256SUMS.txt` 里的校验值。

### 2. 解压到仓库根目录

进入 `physics-question-bank/` 目录，按**先解第二包、再解第一包**的顺序解压，这样可以保留第一包里最新版的 `题库权利声明.txt`：

```sh
python3.12 -m zipfile -e ../physics-bank-02.zip .
python3.12 -m zipfile -e ../physics-bank-01.zip .
```

> 如果用双击或解压软件手动解压，请确保解压出来的 `db/`、`cards/` 和 `tools/` 在同一级目录下，并选择合并文件夹。

### 3. 验证安装并试跑几条命令

```sh
git status --short
python3.12 tools/query_bank.py --limit 1
```

- `git status --short` 应该**没有任何输出**（`db/` 和 `cards/` 已自动被 Git 忽略）；
- 查题结果会显示「**共命中 16426 题**」。

完整库解压即用，已经自带 `4d-v2` 难度评分和离线搜索索引，不需要再初始化数据库，学生档案和历史记录默认全空。可以试着跑几条常用命令：

```sh
# 按章节和难度找题
python3.12 tools/query_bank.py --topic P11 --level L2 --limit 2

# 用大白话指定想练的内容和当前进度，自动防超纲
python3.12 tools/query_bank.py --teaching "出点牛二的题" --taught-through "刚学牛二" --json --with-meta --limit 3

# 离线语义搜题 + 进度限制 + 自动去除换壳重复题
python3.12 tools/query_bank.py --semantic "碰撞后粘在一起，求机械能损失" --up-to P7 --level L2-L4 --type 计算 --unique-family --limit 3

# 按年份查看广东高考原卷整题（需按模板配置本地卷名）
python3.12 tools/gd_originals.py --year 2025
```

### 后续升级与老用户迁移

- **平时只更新程序功能**：在仓库根目录运行 `git pull --ff-only` 就行。你的本地题库、学生记录、个人配置和导出的试卷都在 Git 忽略列表里，**更新代码不会覆盖任何本地数据**。
- **已经录了不少学生记录、以后想换新版数据包时**：保留老目录别删，在新目录重新克隆并解压新版数据包，再按 [学情转移说明](docs/usage.md#更正与数据转移) 把学生档案逐个导出再导进去。历史试卷、错题照片和自己录入的题都安全留在老目录里。

---

## 目录结构与文档导航

### 仓库里都有什么

```text
physics-question-bank/
├── AGENTS.md                 # 给 AI 助手看的操作说明书（大白话查题映射、出卷与审题规范）
├── README.md                 # 项目介绍与上手指南（本文件）
├── LICENSE                   # 个人非商业使用许可 1.0
├── requirements.txt          # 导出 Word/PDF 和解析 PDF 所需的 Python 依赖
├── config/                   # 17 个章节定义、考点/模型/方法标签表、难度打分标准、排版与模拟卷规则
├── docs/                     # 详细命令手册、自建入库指南、考点标注标准与效果评测说明
├── examples/
│   ├── demo.py               # 零依赖快速体验与示例出卷脚本
│   └── gaokao_sample/        # 内置 2024 年高考真题示例库（279 题，只读）
├── tools/                    # 找题、审题、组卷、教案、学情管理、建索引与入库工具
├── tests/                    # 自动化回归测试（run_all.py）和完整库体检脚本（audit.py）
├── db/                       # [解压完整包后生成，Git 忽略] 本地 SQLite 主库与离线搜索索引
├── cards/                    # [解压完整包后生成，Git 忽略] 16,426 道题卡与公式/插图文件
└── 交付/                     # [出卷时自动生成，Git 忽略] 按学生和卷次归档的双版 Word/PDF 与草稿快照
```

### 进阶文档与配置文件

| 文件 | 里面写了什么 |
| --- | --- |
| [docs/usage.md](docs/usage.md) | 完整命令手册：[检索参数](docs/usage.md#检索参数) · [日常刷题包](docs/usage.md#日常刷题包) · [广东模拟卷与专题教案](docs/usage.md#广东模拟卷与专题教案) · [学生学情](docs/usage.md#学生学情) · [错题照](docs/usage.md#错题照) · [更正与数据转移](docs/usage.md#更正与数据转移) |
| [AGENTS.md](AGENTS.md) | AI 助手协作规范：口语需求怎么转成命令参数、出卷硬约束、审题与入库规则 |
| [docs/ingest_guide.md](docs/ingest_guide.md) | 自建入库指南：怎么把自己的 Word、文本 PDF 和扫描卷导入题库 |
| [docs/concept_annotation_spec.md](docs/concept_annotation_spec.md) | 考点、模型、方法三维标签的标注口径与验收方法 |
| [docs/teaching_tasks.md](docs/teaching_tasks.md) | 用脱敏后的真实教学需求评估出卷效果的方法与样例 |
| [config/taxonomy.json](config/taxonomy.json) | 高中物理 17 个章节板块编码（`P1`–`P17`）与教学顺序 |
| [config/profile_v2_rubric.md](config/profile_v2_rubric.md) | `4d-v2` 四维难度打分标准 |
| [config/concepts.json](config/concepts.json) | 考点、物理模型与解题方法的标准标签及别名表 |
| [config/layout.json](config/layout.json) / [config/paper_structure.json](config/paper_structure.json) | 试卷统一版式参数（字体/行距/留白/卷头）与广东模拟卷结构校验规则 |

---

## 进阶使用与维护

- **跑一遍自动化测试**：在虚拟环境下运行 `.venv/bin/python tests/run_all.py`（需要 LibreOffice，不需要安装完整题库）。装了完整数据包后，还可以运行 `.venv/bin/python tests/audit.py --expected-count 16426` 检查 16,426 道题和所有图片素材是否完整。
- **从零建一个完全空白的自有题库**：新克隆仓库并装好依赖后，运行 `.venv/bin/python tools/init_db.py` 初始化空库，再按 [自建入库指南](docs/ingest_guide.md) 导入你自己的题目。[PDF 题源模板](config/pdf_sources.example.json) 和 [广东原卷模板](config/gd_originals.example.json) 可以复制后去掉 `.example` 后缀按需填写。如果你主动调用外部大模型帮忙打标签或识图，请先自行确认要发送的资料内容。
- **重新生成内置高考示例库**：在装有纯数据包的目录运行 `tools/export_sample_bank.py --year 2024`（仅提取指定年份的官方高考真题，自动去重、保留出处与插图、重建搜索索引并确保体积不超过 20 MB）；单独校验可运行 `tools/export_sample_bank.py --check --year 2024`。
- **校验完整数据包边界**：只有完整题库数据发生变化时，才需要运行 `python3.12 tools/check_data_packs.py <两个ZIP所在目录>`，检查压缩包完整性和路径冲突，并自动生成 `SHA256SUMS.txt`。日常改代码直接提交源码即可。

---

## 版权与使用许可

本系统的原创代码、检索与组卷规则的具体实现、项目文档及自编示例由项目作者及相应贡献者享有著作权，适用 [高中物理题库系统个人非商业使用许可 1.0](LICENSE)。**个人可免费使用、修改和分享源码，用于学习、研究、备课和非商业教学，禁止任何形式的商业使用。** 分享源码或修改版时，须保留原有署名、版权声明和许可全文，并注明修改内容。

内置真题和完整题库中收录的第三方试题、答案、解析、图表及插图，其著作权归原作者或其他合法权利人所有。本项目许可不涵盖这些第三方资料，亦不授予其使用或再分发权利。第三方软件适用各自的许可条款。
