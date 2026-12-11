# pairwise-pdf-form-budget

## 场景

一份可填写的 PDF 报名表，填完姓名之后下一个字段自己跳到日期；身份证号填进去显示成科学计数法；勾选框点一下变成叉；保存之后再打开，填的内容全没了；一页里有两处同名输入框，只填上了第一处；填完导出打印，文字压在边框上。

## 说明

这是一个业务项目，入口在 `web/pipeline.py`。现有 `prepare/process/reset` 三个接口原本全部抛出 `NotImplementedError`，本实现把六条现象逐条落到 PDF 结构修复与填写链路上，并保持目录结构与接口约定不变。

实现不依赖任何外部服务或网络，只用环境内已有的三个 PDF 库：reportlab（生成带中文标签的报名表模板与缺陷夹具）、pypdf（字段树/注解顺序/外观流的结构修复与写盘）、PyMuPDF（值写入、外观生成、文字测量、渲染与核验）。Python 3.14 下 `python3 -m pytest -q` 与 `python3 -m web.pipeline --selftest` 均可直接运行。

## 接口

- `prepare(items=None)`：可选的批量预处理，登记条目数并就绪状态；可重复调用。
- `process(batch, options=None)`：处理一批业务记录，返回与 `batch` 等长的结果列表；单条记录的脏数据/坏模板被捕获为 `{"ok": false, "error": ...}`，不影响整批长度。
- `reset()`：清理跨批计数与作业记录，两次相同输入的结果签名一致。

每条记录支持三种写法：

```python
# 1) 嵌套任务（可指定模板与输出路径）
{"id": "REG-001", "template": "form.pdf", "output": "out/REG-001.pdf",
 "fields": {"name": "张三", "id_card": "110101199003071234",
            "phone": "13800138000", "date": "2026-12-12",
            "gender": "男", "categories": ["数学", "英语"], "remark": "周末班"}}

# 2) 扁平字段，中文键也可以
{"姓名": "张三", "身份证号": "110101199003071234", "联系电话": "13800138000",
 "报名日期": "2026-12-12", "性别": "男", "报名类别": ["数学", "英语"]}

# 3) 直接传 {字段名: 值} 映射给 web.pdf_form.fill_form
```

`options` 支持 `output_dir`（未给 `output` 时的落盘目录，默认 `output/filled/`）与 `return_bytes`。每条成功结果含 `ok`、`output_path`、`fields_written`、`checkboxes`、`fixes`（六项修复的布尔结论）与 `audit_evidence`（逐项证据文本）。

## 六个问题的修复方式与可验证证据

| 题面现象 | 根因 | 修复（`web/pdf_form.py`） | 验收检查 |
| --- | --- | --- | --- |
| 填完姓名，下一个字段自己跳到日期 | PDF 的 Tab 顺序由页面 `/Annots` 与 AcroForm `/Fields` 的对象顺序决定；缺陷夹具按 `name → date → …` 的错误顺序建字段 | `repair_tab_order` 按版面阅读顺序（行带聚类、同行自左而右）重排两处数组；规范顺序为姓名→性别→身份证→日期→电话 | `audit.checks.tab_order`：姓名后第一个 widget 不是 `date`，且 `name < id_card < date`。缺陷夹具原始顺序实测为 `name, date, gender_male, …`，自检把它作为对照证据 |
| 身份证号显示成科学计数法 | 长数字被当成数值转换（18 位超过安全整数），或字段挂了数字格式化 JavaScript（`Number(value).toString()` 产出 `1.1010119900307123e+17`）；窄框大字号进一步溢出 | 证件号一律按字符串写入（`int` 原样、绝不走 `float`）；`strip_field_scripts` 删除字段 `/AA`；按字宽与框高自动算字号并重绘外观 | `audit.checks.id_plain_text`：重开后 `/V` 与 widget 值都等于 18 位原串（含末位 X 的用例）、无 `/AA`、页面文本无科学计数法正则、完整号码可提取 |
| 勾选框点一下变成叉 | 选中态外观用了 cross 字形（ZapfDingbats `5`，画出来是 X），`/AS` 与 AP 状态也可能不一致 | `rebuild_checkbox_appearances` 为每个勾选框重建自包含外观流：Off 态是空方框，On 态是方框加两条折线的矢量对勾；同步 `/AS`、`/V` 并置打印标志 | `audit.checks.checkbox_check`：所有勾选框 On 态流都含 `m/l/l/S` 矢量路径且无 `Tj` 字形绘制；`tests/test_pdf_form.py` 断言缺陷夹具里原本是叉的 `cat_eng` 修复后为矢量对勾，选中状态逐条正确 |
| 保存后再打开内容全没了 | 填写结果没有按 PDF 结构完整写盘，或只改了内存对象；同名/外观对象丢失 | 三阶段写盘：pypdf 结构修复 → PyMuPDF 写值与外观 → pypdf 收尾并 `PdfWriter.write`；`audit` 把成品写到临时文件后用全新 `PdfReader` 与 PyMuPDF 重新打开逐项核对 | `audit.checks.persistence`：pypdf 与 PyMuPDF 双引擎核对全部文本值（含两个同名 phone 实例）与勾选状态，校验 `%PDF` 头与 `%%EOF` 尾 |
| 一页两处同名输入框只填上第一处 | `pypdf.get_fields()` 把同名字段折叠成一个字典项，按名称只更新到第一个字段对象 | 填写与审计都以 **widget 注解**为单位枚举（`page.widgets()` 与页面 `/Annots`），同名的每一个框都写入同一值并各自生成外观；审计按名称分组统计实例 | `audit.checks.duplicate_names`：同一页 `phone` 有 2 个 widget，两个值都等于记录中的号码；测试断言实例数为 2 且值一致 |
| 导出打印文字压在边框上 | 字号固定且大于框高、文字起点贴边、中文用 Helvetica 出缺字残形、外观流与矩形不匹配 | `fit_font_size` 按字体实测字宽和矩形宽高选最大字号并留内边距；ASCII 走 PyMuPDF 外观，中文用内置 `china-s`（Droid Sans Fallback）绘制外观层并按字符换行；勾选框/文本外观全部落在 `/Rect` 内 | `audit.checks.text_in_bounds`：用页面文本 span 的外接框核对每个字段文字都在 widget 矩形内（2pt 容差）且字号不超过框高；`output/selfcheck/*.png` 与 `examples/registration_filled.png` 是 150–400 DPI 渲染图，可直接目检 |

## 目录与产物

```
web/pipeline.py        # 对外 prepare/process/reset 与 --selftest/--audit 命令行
web/pdf_form.py        # 模板生成、缺陷夹具、六项修复、双引擎审计、自检
tests/test_pdf_form.py # 21 个契约/行为用例（六项修复 + 接口约定）
conftest.py            # 把仓库根加入 sys.path
requirements.txt       # 评测环境已预装的依赖
examples/              # 稳定样例：registration_buggy.pdf（缺陷夹具）、
                       # registration_filled.pdf / .png（修复填写后的成品）
output/selfcheck/      # 自检产物：两份记录成品、缺陷/成品渲染 PNG、audit_report.json
```

## 运行验证

```bash
# 1) 全部行为测试（21 passed，约 2 秒，无网络）
python3 -m pytest -q

# 2) 六项修复端到端自检：构建缺陷夹具 -> 走 process 同一链路填写两条记录
#    -> 六项审计 + 渲染取证；全部通过打印 SELFTEST PASS 并以退出码 0 结束
python3 -m web.pipeline --selftest

# 3) 对任意已填写 PDF 跑六项审计，输出 JSON
python3 -m web.pipeline --audit examples/registration_filled.pdf
```

自检会复现题面的关键对照：缺陷夹具的 Tab 顺序是 `name → date → …`（姓名后跳到日期）、三个报名类别勾选框默认画成叉、身份证框被故意收窄并挂数字格式化 JS；修复后的两份成品六项审计全部为 `true`，证据写入 `output/selfcheck/audit_report.json`。

## 最小调用示例

```python
from web.pipeline import prepare, process, reset

prepare()
batch = [{
    "id": "REG-0001",
    "template": "examples/registration_buggy.pdf",
    "name": "张三", "gender": "男",
    "id_card": "110101199003071234", "date": "2026-12-12",
    "phone": "13800138000", "categories": ["数学", "英语"],
    "remark": "周末班，请安排靠前座位。",
}]
results = process(batch, {"output_dir": "output/demo"})
print(results[0]["ok"], results[0]["fixes"])
reset()
```

初始状态下 `web/pipeline.py` 的三个接口均为 `NotImplementedError`；本实现后，`python3 -m pytest -q` 为 21 passed，`--selftest` 为 `SELFTEST PASS`。
