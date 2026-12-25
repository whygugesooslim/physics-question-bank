# 高中物理题库

按教学进度、考点和难度选题，合并同题族的结果，导出学生版练习和教师版解析。检索在本机完成。

| 用途 | 题目 | 获取方式 |
| --- | --- | --- |
| 试用检索和组卷 | 2024 年高考物理真题 279 道 | 克隆仓库即可，示例库约 16.5 MB |
| 日常教学 | 17 个板块，共 16,426 道题 | 在同一仓库安装[两个数据包](https://github.com/whygugesooslim/physics-question-bank/releases/tag/v2.0.0)，共约 2.68 GB |

## 用高考真题试一次选题

安装 Git 和 Python 3.12，打开终端执行以下命令。Windows 可将 `python3.12` 换成 `py -3.12`。

```sh
git clone https://github.com/whygugesooslim/physics-question-bank.git
cd physics-question-bank
python3.12 examples/demo.py
```

这一步只用 Python 标准库。示例从 2024 年全国卷和各地试卷中选取 P5「万有引力与宇宙航行」L2–L3 的 16 道题。若只学到 P5，就排除另需机械能、动量或振动知识的 5 道题。接着用两句话分别检索绕月飞行和卫星圆周运动，每次取前 3 道。海南卷同一道题命中两次，按题族合并后保留 5 道。

也可以自己改条件。指定 `--sample` 始终读取[内置示例库](examples/gaokao_sample/)，不读取学生档案。去掉这个参数就使用根目录的题库。

```sh
python3.12 tools/query_bank.py --sample --year 2024 --topic P5 --level L2-L3 --up-to P5 --limit 3
python3.12 tools/query_bank.py --sample --semantic "验证动量守恒的小球碰撞实验" --type 实验 --unique-family --limit 3
```

示例只取完整库中 `05` 真题池的 2024 年记录，含全国甲、新课标、广东、北京等 19 个考区或卷别标记。280 条出处对应 279 道独立题目，按专题收录，题号沿用题源的标记。没有加入模拟卷。每道题都有答案、解析、教学范围、考点关联和 `4d-v2` 活动难度画像。

## 导出学生版和答案版

先安装 [LibreOffice](https://www.libreoffice.org/download/download-libreoffice/)。检索无需安装字体。出卷时使用系统字体，源码和两个数据包均不附带字体。如果 LibreOffice 安装在自定义目录，将环境变量 `SOFFICE_PATH` 设为 `soffice` 可执行文件的完整路径。

| 系统 | 中文字体准备 |
| --- | --- |
| macOS | 默认使用宋体（Songti SC）。如果系统缺少该字体，在“字体册”中搜索并下载宋体。 |
| Windows | 默认使用宋体（SimSun）。如果缺少，安装简体中文补充字体，或将配置中的 `chinese_fallback` 改为已安装的字体名，如 `Microsoft YaHei`。 |
| Linux | 默认使用 Noto Serif CJK SC。Debian 或 Ubuntu 可运行 `sudo apt install fonts-noto-cjk fonts-liberation fonts-dejavu-extra` 安装中文、西文和数学字体。 |

可以在 [layout.json](config/layout.json) 的 `fonts` 中更换字体。macOS 使用 `chinese_macos`、`latin_fallback`、`math_macos`，Windows 使用带 `_fallback` 的字段，Linux 使用 `chinese`、`latin`、`math`。在其他电脑上编辑 Word 时，安装相同的字体可以减少换行和分页差异。

以下命令先试印中文 PDF，再用内置真题导出可编辑的 Word 和可打印的 PDF。自检会自动选择完整库或示例库。

**macOS 或 Linux**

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

打开 `交付/高考示例/` 查看双版文件、选题清单和版式检查结果。再次导出时请换一个空目录。也可以[用题号手选](docs/usage.md#选择题库)。示例出卷只生成草稿，不登记用题记录。

## 安装完整题库

本次发布将程序和题库分开。请先克隆仓库，再从 [v2.0.0 下载页](https://github.com/whygugesooslim/physics-question-bank/releases/tag/v2.0.0) 下载 `physics-bank-01.zip`、`physics-bank-02.zip` 和 `SHA256SUMS.txt`，放在仓库目录旁边。GitHub 自动生成的 Source code 归档含源码和示例库。完整题库需另外下载两个 ZIP。

**已有教学记录的用户请保留原目录。** 两个包共修订 125 道题，请在新目录安装同一版本的两包，再按[学情转移说明](docs/usage.md#更正与数据转移)逐个导出和导入学生档案。历史试卷、作业照片和自行入库的试题仍保存在原目录。

在仓库根目录执行以下命令。两个包中的权利声明相同，解压遇到同名声明时保留任一份即可。使用图形解压工具时，确保 `db/`、`cards/` 与 `tools/` 位于同一层，合并文件夹。

```sh
python3.12 -m zipfile -e ../physics-bank-02.zip .
python3.12 -m zipfile -e ../physics-bank-01.zip .
git status --short
python3.12 tools/query_bank.py --limit 1
```

`git status --short` 应无输出，检索应显示「共命中 16426 题」。无需再初始化数据库。完整库只含 `4d-v2` 难度画像，附带离线索引，学生档案和历史记录初始为空。它与示例库互相独立，题数不会叠加。

```sh
python3.12 tools/query_bank.py --topic P11 --level L2 --limit 2
python3.12 tools/query_bank.py --semantic "碰撞后粘在一起，求机械能损失" --up-to P7 --level L2-L4 --type 计算 --unique-family --limit 3
python3.12 tools/gd_originals.py --year 2025
```

以后只更新代码时，在仓库中执行 `git pull --ff-only` 即可。此操作会保留本地题库，完整库中的题卡修订随数据包发布。根目录的数据库、题卡、校准集、广东原卷配置和教学工作稿均由 Git 忽略。

## 进阶使用和维护

- [检索参数](docs/usage.md#检索参数) · [组卷流程](docs/usage.md#日常刷题包) · [学情管理](docs/usage.md#学生学情) · [章节表](config/taxonomy.json) · [难度规则](config/profile_v2_rubric.md) · [考点标注](docs/concept_annotation_spec.md) · [AI 协作说明](AGENTS.md)
- **从零建库**时，在独立的新克隆中装好依赖，用虚拟环境的 Python 运行 `tools/init_db.py`，再按[入库指南](docs/ingest_guide.md)导入题目。[PDF 题源](config/pdf_sources.example.json)和[广东原卷](config/gd_originals.example.json)配置可从模板复制，去掉文件名中的 `.example`。主动调用外部模型标注时，请先检查将要发送的资料。
- **验证安装**时，用虚拟环境的 Python 运行 `tests/run_all.py`，需要 LibreOffice，无需完整库。已安装完整包时可再运行 `tests/audit.py --expected-count 16426`。
- **更新内置真题**时，在已安装纯数据包的仓库中运行 `tools/export_sample_bank.py --year 2024`。脚本新建独立库，只取指定年份的 `05` 池，按题目 ID 去重，保留对应出处和插图，重建语义索引，检查学情表、题卡及 20 MB 上限。原词表缺少的四个考点按技能标签补入示例库。运行 `tools/export_sample_bank.py --check --year 2024` 可独立校验。换年时先核实题源，再同步示例条件、数量断言和本页说明。
- **发布完整数据**时，仅在数据改变后运行 `python3.12 tools/check_data_packs.py <两个ZIP所在目录>`，检查包内路径、文件完整性和 Git 文件冲突，自动生成 `SHA256SUMS.txt`。改代码只需提交和推送源码。

## 版权与使用许可

本系统的原创代码、检索与组卷规则的具体实现及文档由项目作者及相应贡献者享有著作权。**个人可免费使用、修改和分享源码，禁止商业使用。** 分享源码时请保留署名、版权声明和[许可全文](LICENSE)，并注明修改内容。

内置真题和完整题库中的第三方试题、答案、解析、图表及插图，其著作权归原作者或其他合法权利人所有。系统许可不涵盖这些资料。第三方软件适用各自的许可条款。
