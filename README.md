# 高中物理题库

给高中物理教师使用的本地命令行工具。可以按已授章节和难度选题，排除学生做过的题，生成学生版练习和教师版解析。

例如，学生刚学完直线运动。四道备选题里有一道要用牛顿第二定律，另有两道只是换了数字。按章节筛选、再按题族去重，最后留下两种不同的练习。

## 版权与使用许可

本系统的原创代码、检索与组卷规则的具体实现、文档和自编示例由项目作者及相应贡献者享有著作权。**个人可免费使用、修改和分享源码，禁止商业使用。** 分享源码时请保留署名、版权声明和[许可全文](LICENSE)，并注明所作修改。欢迎提交改进。

第三方试题、答案、解析、图表及插图的著作权归原作者或其他合法权利人所有。项目作者不主张这些资料的著作权。系统许可不涵盖第三方题库资料。第三方软件适用各自的许可条款。

## 使用完整题库

完整包包含 16,426 道题、答案和解析，覆盖 [17 个板块](config/taxonomy.json)，附带难度画像、题族、考点关联和离线全文索引。题源保留卷名或来源编号。学生档案和用题历史初始为空。

如果已拿到完整目录，直接在目录中运行下方检索命令。如果拿到的是 `physics-bank-01.zip` 和 `physics-bank-02.zip`，先将它们解压到同一个新目录。两包内容互补，目录中应同时有 `tools/`、`config/`、`db/` 和 `cards/`。macOS 或 Linux 可以在下载位置执行

```sh
python3.12 -m zipfile -e physics-bank-01.zip physics-bank
python3.12 -m zipfile -e physics-bank-02.zip physics-bank
cd physics-bank
```

安装 Python 3.12 后即可找题。Windows 使用 `py -3.12` 替换 `python3.12`。

```sh
python3.12 tools/query_bank.py --topic P11 --level L2 --limit 2
python3.12 tools/query_bank.py --semantic "碰撞后粘在一起，求机械能损失" --up-to P7 --level L2-L4 --type 计算 --unique-family --limit 3
python3.12 tools/gd_originals.py --year 2025
```

源码仓库与题库包分开维护。只克隆源码也能运行下面的示例，或用自己的题源建库。

## 试一次选题

在仓库根目录运行下面的命令。示例只用 Python 3.12 标准库，在内存中创建四道自编题，退出后自动释放。

```sh
python3.12 examples/demo.py
```

Windows 可运行 `py -3.12 examples/demo.py`。第一行应显示

```text
共 4 题，已学直线运动可选 3 题，同题族去重后 2 题。
```

[示例源码](examples/demo.py) 调用正式检索函数。把筛选条件里的 `['P1']` 改为 `['P1', 'P3']`，再运行一次，就能看到加入牛顿运动定律后的结果。

## 可以用它做什么

| 任务 | 用法 |
| --- | --- |
| 建库 | 从 Word、文本 PDF 或扫描件整理题目，核对答案、解析和难度后入库。见[增量入库指南](docs/ingest_guide.md) |
| 找题 | 按章节、题型、难度和考点过滤，也可用自然语言在本地重排结果。见[检索参数](docs/usage.md#检索参数) |
| 组卷 | 生成练习包、广东模拟卷或专题教案，导出可编辑的 Word 和 PDF。见[组卷流程](docs/usage.md#日常刷题包) |
| 记录学情 | 管理已授范围、用题历史和作答记录，按错因推荐练习。见[学情管理](docs/usage.md#学生学情) |

## 安装组卷依赖与自行建库

完整包和源码版都可安装下列依赖。已有完整题库时，跳过最后一行建库命令。

**macOS 或 Linux**

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python tools/init_db.py
```

**Windows 命令提示符**

```bat
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe tools\init_db.py
```

在源码版中，初始化得到空库。按[入库指南](docs/ingest_guide.md)添加自己的题目。PDF 卷组和广东原卷分别参考 [PDF 模板](config/pdf_sources.example.json) 和 [原卷模板](config/gd_originals.example.json)。复制到同一目录、去掉文件名中的 `.example`，再填写本地信息。

导出 PDF 需要 LibreOffice 和可用的中文字体。检索示例可离线运行。主动调用外部模型进行批量标注时，工具会将任务涉及的题目内容交给所选模型处理。

## 测试与资料

- 装好依赖后，用虚拟环境中的 Python 运行 `tests/query_bank_regression.py` 验证检索。运行 `tests/run_all.py` 还需要 LibreOffice。测试使用临时数据。完整包还可用 `tests/audit.py --expected-count 16426` 核对初始题数和素材引用。
- [命令手册](docs/usage.md) · [章节表](config/taxonomy.json) · [难度规则](config/profile_v2_rubric.md) · [考点标注](docs/concept_annotation_spec.md) · [AI 协作说明](AGENTS.md)
- 教学数据保存在本地。`db/`、`cards/`、`shards/`、`交付/` 和个人配置默认不纳入 Git。提交前用 `git diff --cached` 检查改动，尤其留意已有文档和示例中粘贴的内容。
