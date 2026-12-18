# EPLAN Project Direct Analysis

Offline Python tools for existing EPLAN projects. Inspect records and connections, render PDF previews, or apply a checked annotation plan to a new project copy.

这个库直接读取已观察到的 EPLAN 2.9 系列工程表，提供 Python API 和输出 JSON 的命令行工具。无需启动 EPLAN，也不需要原始 PDF。出图是核查用预览，写入功能属实验性；在 EPLAN 中还原、重开和核对之前，请勿用输出替换正式工程。

## 快速开始

安装 [uv](https://docs.astral.sh/uv/) 后，在仓库根目录执行以下命令。项目使用 Python 3.11 及以上版本。

```sh
uv sync --locked
uv run --locked eplan-direct --help
uv run --locked pytest -q
```

测试会在临时目录构造合成数据，不用准备工程。下文的路径、组名、位号和 ID 均为示意。将路径换成私有输入和输出目录，例如本地已忽略的 `work/demo/input` 和 `work/demo/output`。请提前建好输出目录，放在工程数据库之外。所有新 PDF 和工程都必须使用尚不存在的目标路径。

```sh
uv run --locked eplan-direct summary "../private/demo.zw1"
uv run --locked eplan-direct pages "../private/demo.zw1"
```

| 输入 | 读取范围 |
| --- | --- |
| `.zw1` | 从未加密的 7z 备份根目录按表名读取，检查所读数据的 CRC，不把工程解压到磁盘 |
| 数据库目录 | 直接读取目录中的 `Page`、`Function`、`Instance`、`Connection` 各自的 `.eod` 和 `.eox` 文件，跨块记录还需要 `Blob.eod` |
| `.elk` | 按 UTF-16 入口文件第一行定位同一目录下的 `.edb` 文件夹。单独的入口文件不含工程数据 |

请使用已关闭的工程副本或备份，防止读取期间各表发生变化。解析器面向可信输入，单个压缩块和单个表文件的大小上限为 512 MiB。它依赖固定版本的 `py7zr` 内部结构。

## 从工程绘制 PDF

Ubuntu 上用系统的 `/usr/bin/python3` 调用 Cairo，和 uv 环境分开。若缺少依赖，安装 `sudo apt install python3-cairo fonts-noto-cjk fonts-dejavu-core`。只查询或编辑工程不需要这些包。

```sh
uv run --locked eplan-direct render ../private/demo.zw1 ../private/all.pdf
uv run --locked eplan-direct render ../private/demo.zw1 ../private/detail.pdf --group LAB --page 07
uv run --locked eplan-direct render ../private/demo.zw1 ../private/marked.pdf --page-id 91 --strike 42
uv run --locked eplan-direct render ../private/demo.zw1 ../private/checked.pdf --check-text > ../private/text-check.json
```

- 默认绘制全部页。`--page-id` 可重复，与组名、页号条件取交集。按工程的图框或可识别图元范围绘制；`--frame WIDTH HEIGHT` 改用指定的毫米矩形，不加载图框。框外内容会裁掉。
- `--strike` 接受 **Function ID**，可重复，仅在这份 PDF 上加红斜杠。要将斜杠作为图形写入工程副本，请使用下方的 `edit`。
- `--check-text` 在每页的 JSON 报告中增加 `text_overlaps`，列出图框内文字行的重叠范围（图纸坐标，毫米）和两侧的文字、图层、绘制命令号及行号（编号从 1 开始）。它使用实际渲染的字体尺寸和旋转角度，检查文字边界框而非逐个字形，也不检查文字与连线的遮挡。检查只报告、不自动移动文字；发现重叠不改变退出码，脚本可检查各页数组是否为空。
- 渲染器从工程读取标注、图形、内嵌 PNG、图框和符号库，按引脚及绘图接点追踪连线。查看 JSON 中的 `unrouted_connection_ids`、`project_connections_without_page`、`skipped_records_by_kind`、`skipped_symbol_primitives`、`without_symbol_geometry` 和 `missing_glyphs` 了解未还原的内容。部分路径没有足够的顶点，计入 `short_symbol_paths`。
- 未解析的内容可能缺失，字体、动态字段、标注位置和走线可能与 EPLAN 不同。颜色不代表导线规格。预览为页脚留白并缩放，不能作为等比例施工图或接线正确性的证明。

## 查位号、连接和文字

从 `summary` 的 `groups` 找到完整组名，从 `pages` 确定组内页号和页面 ID。页号按字符串精确匹配，保留前导零。

```sh
uv run --locked eplan-direct functions "../private/demo.zw1" --group LAB --tag ZX801
uv run --locked eplan-direct connections "../private/demo.zw1" --group LAB --tag ZX801
uv run --locked eplan-direct texts "../private/demo.zw1" --group LAB --page 07 --contains "lamp"
uv run --locked eplan-direct audit "../private/demo.zw1" --group LAB
```

- `functions` 返回功能对象、坐标、位号组成字段、属性和端点索引。同一位号可能出现在多页，也可能同时表示线圈和触点。
- `connections` 保留两端的对象类型、对象 ID、内部端点索引和原始端子标签。带 `--tag` 时按匹配的功能对象查询，包含相关跨页连接。省略位号时，页号和组名筛选连接记录自身的页面。
- `texts` 只查询图形文字，保留语言标记与换行。页标题和功能描述请分别查 `pages`、`functions` 的 `properties`。空字符串与缺失字段分开表示。
- 默认保留图框外对象。可在 `functions`、`texts` 或 `audit` 添加 `--frame WIDTH HEIGHT`，按原点为左下角的矩形筛选，单位为毫米。筛选不改变连接表。
- 标准输出是 UTF-8 JSON。正常完成返回 0，包括查到待复核项的情况。参数错误、已识别的格式错误或文件读取失败返回 2，诊断信息写入标准错误。

## 在副本上修改标注或加斜杠

先用上述查询核对页面、对象 ID、属性索引和完整旧值。生成一份与本次输入绑定的空计划，编辑其中的 `changes`，保留原来的 `revision`。计划文件应放在数据库目录外，使用 UTF-8；注意 shell 的 `>` 会覆盖已有计划。

```sh
uv run --locked eplan-direct revision ../private/demo.zw1 > ../private/plan.json
```

以下是合成示例，分别修改图形文字、添加功能属性、移除页属性、给元件加斜杠。只取需要的操作，示例中的版本占位符不能直接使用。

```json
{
  "revision": "<保留 revision 命令产生的 64 位十六进制值>",
  "changes": [
    {"table":"Instance","id":81,"field":"text","old":"zh_CN@指示灯;","new":"zh_CN@运行灯;"},
    {"table":"Function","id":42,"key":20024,"index":0,"old":null,"new":"zh_CN@试验;"},
    {"table":"Page","id":91,"key":11011,"index":0,"old":"zh_CN@样例;","new":null},
    {"table":"Function","id":42,"field":"strike","old":false,"new":true}
  ]
}
```

```sh
uv run --locked eplan-direct edit ../private/demo.zw1 ../private/trial.zw1 --plan ../private/plan.json
uv run --locked eplan-direct render ../private/trial.zw1 ../private/after.pdf --page-id 91
```

- `Instance.text` 用 `texts` 的 `id` 和完整 `raw`；支持已有页面文字记录的文本字段，不创建新文字对象。`Function` 支持 `properties` 中的 20011、20024、20025、20027，`Page` 支持 11011。用 `key` 和 `index` 一起定位。新增字段不一定有对应的显示位置，可用查询命令读回。
- `old: null` 表示字段原先不存在，`new: null` 表示移除字段，不删除记录。`""` 是空字符串。替换多语言文字时保留语言标记、语言顺序和结束分号。转义换行用 `\n`。每个目标只写一次，不支持改位号、改引用或删电路。
- `Function.strike` 在同页新增一条独立直线，返回 `strikes` 中的图元 ID 和坐标；元件、连接及其电气语义不变。仅适用于能解析符号范围、有同页普通线模板、可复用槽位和已识别索引空间的布局。不满足条件时可改用 PDF 叠加标记。
- 在 Linux 上，`.zw1` 输入生成新 `.zw1`；数据库目录或 `.elk` 输入生成新数据库目录，不生成入口文件。`revision` 是备份的 SHA-256 或完整数据库目录摘要。空计划可验证原样复制。版本、旧值、记录边界、现有压缩或溢出容量、备份结构等不符合要求时拒绝写出。所有操作一起在临时副本上复查，成功才发布；再次编辑请对新副本重新生成计划。

## 解读检查结果

`audit` 以同组、同位号和功能定义为检查范围。下列规则用于定位需要人工核实的图页。

| 规则 | 含义 |
| --- | --- |
| `no-ports` | 已识别的 501、502、1000 类具名符号在连接表中没有对应端点 |
| `port-count` | 去重后的内部端点数与显式指定的数量不一致 |
| `repeated-tag` | 同组同类存在多个同名对象，检查 200、501、502、1000 和带规格的 201 类符号 |
| `no-matching-coil` | 带规格的 201 类触点在所选范围内找不到同名 200 类线圈 |

如果已确认某工程的定义码 502 在检查范围内都应接入六个端点，可以加上 `--expect-ports 502 6`。该参数可重复使用。不同符号库、重复表示、备用支路和图框筛选都可能影响结果。端点齐全不能证明接线正确，图纸异常也不能证明实物异常。

## Python API

```python
from eplan_direct import audit, read_project

project = read_project("../private/demo.zw1")

for symbol in project.find("ZX801", group="LAB"):
    print(symbol.id, symbol.page_id, symbol.value(20024))
    for connection in project.links(symbol.id):
        print(connection.id, connection.a, connection.b)
    for text in project.nearby(symbol.id, dx=20, dy=30):
        print(text.id, text.raw)

for finding in audit(project, group="LAB"):
    print(finding)
```

`nearby` 只按同页坐标返回候选文字。使用前要核对实际归属。可选的 `eplan_direct.geometry` 能从调用方提供的 PyMuPDF 矢量线段中提取竖线端点，并用 `missing_pins` 比对指定符号的引脚偏移。该方法要求对应版本的未旋转、未裁切、等比例 PDF，并由调用方确认线色、偏移和容差。核心库不依赖 PDF 软件。

Python 也可用 `render_pdf(source, destination, page_ids=[91], strike=[42])`、`source_revision(source)`、`load_plan(path)` 和 `apply_edits(source, destination, plan)`，均从 `eplan_direct` 导入。渲染与编辑返回与 CLI 同结构的字典。

## 范围与后续维护

本工具只识别部分文件布局，不从读取模型重新生成工程。写入基于原始表定点修改，保留未涉及的成员；本地回读、索引和归档检查不等于 EPLAN 兼容性验证。修改方向、定位方式和验证要求见 [AGENTS.md](AGENTS.md)。

公开提交只接受通用代码、说明和合成测试。输入、PDF、计划、导出的 JSON、截图和日志都可能含私有信息，请保存在非版本控制的私有目录，切勿提交或上传。
