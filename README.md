# EPLAN Project Direct Analysis

Offline Python tools for inspecting existing EPLAN projects. Read a `.zw1` backup or an unpacked database, trace connections by object ID, and locate original text for later edits. The current release is read-only.

这个库面向已有工程的核查和维护。它直接读取部分工程记录，提供 Python API 和输出 JSON 的命令行工具。解析过程在本地完成，无需启动 EPLAN。当前支持已验证的 2.9 系列表结构，其他版本可能无法读取。

## 快速开始

安装 [uv](https://docs.astral.sh/uv/) 后，在仓库根目录执行以下命令。项目使用 Python 3.11 及以上版本。

```sh
uv sync --locked
uv run --locked eplan-direct --help
uv run --locked pytest -q
```

测试会在临时目录构造合成数据，不用准备工程。下面的路径、组名和位号都是示意。请把实际工程放在仓库之外，将命令中的路径换成自己的文件路径。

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

## 范围与后续维护

这是根据观察到的文件布局实现的独立读取器。它读取索引头的槽位长度与数量，跳过已删除的槽位，核对记录标识并还原支持的压缩数据。字段解析只覆盖已识别的结构，不能替代完整工程检查，也不能用解析结果重新生成工程。

下一步面向已有工程的定点修改，包括统一文字语言、精简描述和清理过时电路。当前版本没有写回命令。修改方向、定位方式和验证要求见 [AGENTS.md](AGENTS.md)。

公开提交只接受通用代码、说明和合成测试。输入文件、导出的 JSON、截图和日志都可能含私有信息，请保存在仓库之外。
