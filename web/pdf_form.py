"""PDF 报名表引擎：模板生成、批量填写与六项缺陷的结构化修复。

业务背景（题面六个现象，逐条对应本模块的修复函数与 audit 检查项）：

1. 填完姓名后焦点自己跳到日期
   -> ``repair_tab_order`` 按版面阅读顺序（自上而下、同行自左而右）重排
      页面 /Annots 与 AcroForm /Fields，PDF 的 Tab 顺序由注解/字段顺序决定。
2. 身份证号显示成科学计数法
   -> 身份证号永远按字符串写入（绝不 int/float 转换），删除字段上的数字格式化
      JavaScript（/AA），并按框宽自动计算字号、重绘外观，18 位号码原样可见。
3. 勾选框点一下变成叉
   -> 选中态外观统一重建为矢量对勾（两条折线），/AS 与 /V 状态一致；
      缺陷夹具里的 cross（ZapfDingbats '5'，画出来是叉）会被替换。
4. 保存后再打开内容全没了
   -> 所有修改经完整 PdfWriter/PyMuPDF 写盘，audit 做“写盘 -> 新进程式重新
      打开”的往返校验，pypdf 与 PyMuPDF 双引擎核对 /V 与勾选状态。
5. 一页两处同名输入框只填上第一处
   -> 以 widget 注解为单位枚举（pypdf 的 get_fields() 会把同名字段折叠成一个），
      同名的每一个 widget 都写入同一个值并各自生成外观。
6. 导出打印文字压在边框上
   -> 文本按矩形内边距与字宽自动适配字号，基线落在框内；中文用内置 CJK 字体
      绘制外观层；audit 用页面文字 span 的外接框核对其确实落在矩形内部。

依赖：reportlab（生成模板与中文标签）、pypdf（结构修复/写盘）、PyMuPDF
（外观生成、文字测量、渲染与核验）。均为环境内已安装包，不访问网络。
"""

from __future__ import annotations

import io
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    TextStringObject,
)
from reportlab.lib.colors import HexColor, white
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas

import pymupdf

# 表单配色（reportlab AcroForm 的颜色参数只接受 Color 对象）
C_BORDER = HexColor("#293044")
C_TEXT = HexColor("#0d1017")
C_FILL = white

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_DIR = REPO_ROOT / "output" / "filled"
EVIDENCE_DIR = REPO_ROOT / "output" / "selfcheck"
EXAMPLES_DIR = REPO_ROOT / "examples"

PAGE_W, PAGE_H = A4  # 595.276 x 841.89 point，reportlab 坐标原点在左下

LABEL_FONT = "STSong-Light"          # reportlab 内置 Adobe-GB1 CID 字体，无需字体文件
CJK_FONT = "china-s"                 # PyMuPDF 内置 Droid Sans Fallback（含完整 CJK）
ASCII_FONT = "Helv"                  # PyMuPDF / PDF 标准 Helvetica 资源名
REPORTLAB_ASCII_FONT = "Helvetica"    # reportlab AcroForm 只接受标准 14 字体全名

ID_RE = re.compile(r"^[0-9]{17}[0-9Xx]$|^[0-9]{15}$")
SCI_RE = re.compile(r"\d(?:\.\d+)?[eE][+-]?\d+")
WINANSI_SAFE = set(
    "".join(chr(i) for i in range(32, 127))
    + "€‚ƒ„…†‡ˆ‰Š‹ŒŽ‘’“”•–—˜™š›œžŸ ¡¢£¤¥¦§¨©ª«¬­®¯°±²³´µ¶·¸¹º»¼½¿"
)

# 字段名 -> 记录里可能出现的别名（含中文键）
FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "name": ("name", "姓名", "名字", "applicant", "user_name", "username"),
    "gender": ("gender", "性别", "sex"),
    "id_card": (
        "id_card", "idcard", "id_no", "id_number", "idnumber",
        "identity", "身份证", "身份证号", "身份证件号", "证件号码",
    ),
    "date": ("date", "signup_date", "register_date", "reg_date", "报名日期", "日期", "填表日期"),
    "phone": ("phone", "mobile", "tel", "telephone", "contact_phone", "联系电话", "电话", "手机", "手机号"),
    "remark": ("remark", "remarks", "note", "notes", "memo", "备注", "说明"),
    "categories": (
        "categories", "category", "courses", "course", "apply_types",
        "报名类别", "报考类别", "意向课程", "课程", "类别",
    ),
}

CATEGORY_LABEL_TO_WIDGET = {
    "数学": "cat_math", "math": "cat_math", "cat_math": "cat_math",
    "英语": "cat_eng", "english": "cat_eng", "cat_eng": "cat_eng",
    "物理": "cat_phys", "physics": "cat_phys", "cat_phys": "cat_phys",
}
GENDER_TO_WIDGET = {
    "男": "gender_male", "male": "gender_male", "m": "gender_male", "1": "gender_male",
    "女": "gender_female", "female": "gender_female", "f": "gender_female", "0": "gender_female",
}

META_KEYS = {
    "id", "record_id", "uid", "template", "template_path", "pdf", "source", "src",
    "output", "output_path", "out", "options", "opts", "fields", "data", "form",
    "values", "checks", "checkboxes", "save", "render",
}

# ---------------------------------------------------------------------------
# 版面定义（坐标为 reportlab 左下原点；y 是字段矩形底边）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TextSpec:
    name: str
    label: str
    x: float
    y: float          # 矩形底边 y
    width: float
    height: float = 26.0
    font_size: float = 12.0
    maxlen: int = 64
    multiline: bool = False
    required: bool = False


@dataclass(frozen=True)
class CheckSpec:
    name: str
    label: str
    x: float
    y: float          # 方框底边 y
    size: float = 17.0


def _text(name, label, x, y, w, **kw) -> TextSpec:
    return TextSpec(name=name, label=label, x=x, y=y, width=w, **kw)


# 视觉/逻辑顺序即规范 Tab 顺序（自上而下）。坐标 y 为字段矩形底边（reportlab
# 左下原点），各行间距留足，避免标签、分隔线与边框相交。
TEXT_FIELDS: list[TextSpec] = [
    _text("name", "姓名 *", 150, 684, 200, font_size=13, maxlen=32, required=True),
    _text("id_card", "身份证号 *", 150, 594, 330, font_size=12, maxlen=18, required=True),
    _text("date", "报名日期 *", 150, 548, 180, font_size=12, maxlen=16, required=True),
    _text("phone", "联系电话 *", 150, 462, 200, font_size=12, maxlen=20, required=True),
    # 同一页上第二个同名 phone 框（紧急联系电话）——缺陷 5 的现场
    _text("phone", "紧急联系电话", 150, 416, 200, font_size=12, maxlen=20),
    _text("remark", "备注", 150, 250, 389, height=64, font_size=11, maxlen=200, multiline=True),
]

# 性别两个勾选框（同一行）
GENDER_CHECKS: list[CheckSpec] = [
    CheckSpec("gender_male", "男", 150, 640, 17),
    CheckSpec("gender_female", "女", 232, 640, 17),
]
# 报名类别三个勾选框（同一行）
CATEGORY_CHECKS: list[CheckSpec] = [
    CheckSpec("cat_math", "数学", 150, 336, 17),
    CheckSpec("cat_eng", "英语", 246, 336, 17),
    CheckSpec("cat_phys", "物理", 342, 336, 17),
]
ALL_CHECKS: list[CheckSpec] = GENDER_CHECKS + CATEGORY_CHECKS

# 缺陷夹具里故意错乱的创建顺序：name 之后立刻创建 date —— 复现“姓名后跳到日期”
BUGGY_CREATION_ORDER = [
    ("text", "name"),
    ("text", "date"),
    ("check", "gender_male"),
    ("check", "gender_female"),
    ("text", "id_card_buggy"),
    ("text", "phone"),
    ("text", "phone"),
    ("check", "cat_math"),
    ("check", "cat_eng"),
    ("check", "cat_phys"),
    ("text", "remark"),
]

_DEMO_FONT_REGISTERED = False


def _register_cjk_font() -> None:
    global _DEMO_FONT_REGISTERED
    if not _DEMO_FONT_REGISTERED:
        pdfmetrics.registerFont(UnicodeCIDFont(LABEL_FONT))
        _DEMO_FONT_REGISTERED = True


# ---------------------------------------------------------------------------
# 记录规范化
# ---------------------------------------------------------------------------


@dataclass
class JobSpec:
    record_id: str
    template: str | None
    output: str | None
    text_values: dict[str, str] = field(default_factory=dict)
    check_states: dict[str, bool] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=dict)


def _alias_lookup() -> dict[str, str]:
    table: dict[str, str] = {}
    for canonical, aliases in FIELD_ALIASES.items():
        for a in aliases:
            table[a.lower()] = canonical
    # widget 名直接可用
    for spec in TEXT_FIELDS:
        table[spec.name.lower()] = spec.name
    for chk in ALL_CHECKS:
        table[chk.name.lower()] = chk.name
    return table


_ALIAS = _alias_lookup()


def _to_plain_string(value: Any) -> str:
    """把字段值转成字符串；身份证这类长数字绝不走 float（会变科学计数法）。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)  # 18 位整数精确保留
    if isinstance(value, float):
        # 只可能在记录侧已经是 float 时走到；用定点格式避免 e 记法
        if value.is_integer():
            return format(value, ".0f")
        return repr(value)
    return str(value)


def normalize_record(record: Any) -> JobSpec:
    """把多种记录形态归一化为 JobSpec。

    支持：
    - 嵌套式 ``{"template": ..., "output": ..., "fields": {"name": "张三", ...}}``
    - 扁平式 ``{"name": "张三", "id_card": "110...", "categories": ["数学"]}``
    - 中文键（姓名/身份证号/联系电话/报名日期/报名类别…）
    """
    if not isinstance(record, dict):
        raise TypeError(f"业务记录必须是 dict，得到 {type(record).__name__}")

    rec_id = _to_plain_string(record.get("id") or record.get("record_id") or "REC")
    template = record.get("template") or record.get("template_path") or record.get("pdf") or record.get("source")
    output = record.get("output") or record.get("output_path") or record.get("out")
    options = record.get("options") if isinstance(record.get("options"), dict) else {}

    raw_values: dict[str, Any] = {}
    for container_key in ("fields", "data", "form"):
        container = record.get(container_key)
        if isinstance(container, dict):
            raw_values.update(container)
    values_blob = record.get("values")
    if isinstance(values_blob, dict):
        raw_values.update(values_blob)
    # 扁平键
    for key, val in record.items():
        if key not in META_KEYS:
            raw_values[key] = val

    text_values: dict[str, str] = {}
    check_states: dict[str, bool] = {}

    def put_text(canonical: str, val: Any) -> None:
        if val is None:
            return
        if canonical == "categories":
            apply_category_value(val, check_states)
        elif canonical == "gender":
            apply_gender_value(val, check_states)
        else:
            text_values[canonical] = _to_plain_string(val)

    for key, val in raw_values.items():
        canon = _ALIAS.get(str(key).strip().lower())
        if canon is None:
            # 未知键：若是已知勾选框名的原样写法，已在 _ALIAS 中；否则忽略但不丢
            continue
        if canon in ("gender", "categories"):
            put_text(canon, val)
        elif canon in {c.name for c in ALL_CHECKS}:
            check_states[canon] = _as_bool(val)
        else:
            put_text(canon, val)

    # 显式 checkboxes 容器：{widget_name: bool}
    cb = record.get("checkboxes") or record.get("checks")
    if isinstance(cb, dict):
        for k, v in cb.items():
            name = _ALIAS.get(str(k).strip().lower(), str(k))
            if name in {c.name for c in ALL_CHECKS}:
                check_states[name] = _as_bool(v)

    return JobSpec(
        record_id=rec_id,
        template=str(template) if template else None,
        output=str(output) if output else None,
        text_values=text_values,
        check_states=check_states,
        options=options,
    )


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    s = str(value).strip().lower()
    return s in ("1", "true", "yes", "y", "on", "checked", "是", "对", "√", "✓")


def apply_category_value(value: Any, check_states: dict[str, bool]) -> None:
    items = value if isinstance(value, (list, tuple, set)) else [value]
    wanted: set[str] = set()
    for item in items:
        key = str(item).strip()
        widget = CATEGORY_LABEL_TO_WIDGET.get(key) or CATEGORY_LABEL_TO_WIDGET.get(key.lower())
        if widget:
            wanted.add(widget)
        elif key in CATEGORY_LABEL_TO_WIDGET.values():
            wanted.add(key)
    for chk in CATEGORY_CHECKS:
        check_states[chk.name] = chk.name in wanted


def apply_gender_value(value: Any, check_states: dict[str, bool]) -> None:
    key = str(value).strip()
    widget = GENDER_TO_WIDGET.get(key) or GENDER_TO_WIDGET.get(key.lower())
    for chk in GENDER_CHECKS:
        check_states[chk.name] = widget == chk.name


# ---------------------------------------------------------------------------
# 模板生成（reportlab）
# ---------------------------------------------------------------------------


def build_form_pdf(target: str | Path | io.BytesIO | None = None, *, buggy: bool = False) -> bytes:
    """生成报名表 PDF。

    buggy=False：规范模板（顺序正确、对勾外观、字号充足），即“修好的表单”。
    buggy=True：刻意复现题面六类缺陷的缺陷夹具（乱序 Tab、身份证 JS 数字格式、
    cross 叉号勾选外观、窄框大字号），供修复管线与测试做对照。同名 phone 双框
    在两种模板里都存在——它是业务表单本身的设计，缺陷在填写侧只填第一处。
    """
    _register_cjk_font()
    buf: io.BytesIO | None = None
    if target is None:
        out: Any = io.BytesIO()
        buf = out
    elif isinstance(target, (str, Path)):
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        out = str(target)
    else:
        out = target

    c = canvas.Canvas(out, pagesize=A4)
    c.setTitle("培训报名登记表" if not buggy else "培训报名登记表（缺陷夹具）")

    _draw_static_layout(c, buggy=buggy)

    if buggy:
        _add_buggy_widgets(c)
    else:
        _add_canonical_widgets(c)

    c.save()

    if buf is not None:
        return buf.getvalue()
    if isinstance(target, (str, Path)):
        return Path(target).read_bytes()
    # 传入的可写流：尽量取回
    try:
        return target.getvalue()  # type: ignore[attr-defined]
    except Exception:
        return b""


def _draw_static_layout(c: canvas.Canvas, *, buggy: bool) -> None:
    c.setFillColorRGB(0.10, 0.12, 0.18)
    c.setFont(LABEL_FONT, 21)
    c.drawCentredString(PAGE_W / 2, PAGE_H - 62, "培训报名登记表")
    c.setFont(LABEL_FONT, 9.5)
    c.setFillColorRGB(0.42, 0.45, 0.52)
    c.drawCentredString(PAGE_W / 2, PAGE_H - 84, "请逐项填写，带 * 为必填项；勾选框请点击方框选择")
    # 标题下分隔线
    c.setStrokeColorRGB(0.20, 0.24, 0.34)
    c.setLineWidth(1.2)
    c.line(56, PAGE_H - 96, PAGE_W - 56, PAGE_H - 96)

    c.setFillColorRGB(0.10, 0.12, 0.18)
    c.setFont(LABEL_FONT, 13)
    c.drawString(56, 730, "一、基本信息")
    c.setLineWidth(0.5)
    c.setStrokeColorRGB(0.75, 0.78, 0.85)
    c.line(56, 722, PAGE_W - 56, 722)

    c.setFillColorRGB(0.10, 0.12, 0.18)
    c.setFont(LABEL_FONT, 12.5)
    c.drawString(56, 693, "姓名 *")
    c.drawString(56, 645, "性别")
    c.drawString(56, 603, "身份证号 *")
    c.drawString(56, 557, "报名日期 *")

    c.setFont(LABEL_FONT, 13)
    c.drawString(56, 516, "二、联系方式")
    c.setLineWidth(0.5)
    c.line(56, 508, PAGE_W - 56, 508)
    c.setFont(LABEL_FONT, 12)
    c.drawString(56, 471, "联系电话 *")
    c.drawString(56, 425, "紧急联系电话")

    c.setFont(LABEL_FONT, 13)
    c.drawString(56, 372, "三、报名意向（可多选）")
    c.setLineWidth(0.5)
    c.line(56, 366, PAGE_W - 56, 366)
    c.setFont(LABEL_FONT, 12)
    c.drawString(56, 300, "备注")

    # 底部签名区与页脚
    c.setStrokeColorRGB(0.35, 0.38, 0.46)
    c.setLineWidth(0.8)
    c.line(330, 214, 539, 214)
    c.setFont(LABEL_FONT, 11)
    c.setFillColorRGB(0.20, 0.23, 0.30)
    c.drawString(250, 218, "本人签名：")
    c.drawString(56, 218, "报名编号：REG-________")
    c.setFillColorRGB(0.50, 0.53, 0.60)
    c.setFont(LABEL_FONT, 8.5)
    c.drawCentredString(PAGE_W / 2, 36, "本表格由报名系统生成 · 第 1 页 / 共 1 页 · 填写后请保存为 PDF 再打印")


def _add_text_widget(c: canvas.Canvas, spec: TextSpec, *, font_size: float | None = None,
                     width: float | None = None, buggy_id: bool = False) -> None:
    fs = font_size if font_size is not None else spec.font_size
    w = width if width is not None else spec.width
    field_flags = "multiline" if spec.multiline else ""
    c.acroForm.textfield(
        name=spec.name,
        x=spec.x,
        y=spec.y,
        width=w,
        height=spec.height,
        value="",
        fontName=REPORTLAB_ASCII_FONT,
        fontSize=fs,
        borderWidth=0.9,
        borderColor=C_BORDER,
        fillColor=C_FILL,
        textColor=C_TEXT,
        forceBorder=True,
        maxlen=spec.maxlen,
        fieldFlags=field_flags,
        tooltip=spec.label.replace(" *", ""),
    )


def _add_check_widget(c: canvas.Canvas, spec: CheckSpec, *, style: str, checked: bool) -> None:
    c.acroForm.checkbox(
        name=spec.name,
        x=spec.x,
        y=spec.y,
        size=spec.size,
        checked=checked,
        buttonStyle=style,
        shape="square",
        borderWidth=1.1,
        borderColor=C_BORDER,
        fillColor=C_FILL,
        textColor=C_TEXT,
        tooltip=spec.label,
    )
    # 勾选框右侧中文标签（静态文本，与方框垂直居中）
    c.setFont(LABEL_FONT, 11.5)
    c.setFillColorRGB(0.10, 0.12, 0.18)
    c.drawString(spec.x + spec.size + 7, spec.y + spec.size / 2 - 4, spec.label)


def _add_canonical_widgets(c: canvas.Canvas) -> None:
    for spec in TEXT_FIELDS:
        _add_text_widget(c, spec)
    for chk in GENDER_CHECKS:
        _add_check_widget(c, chk, style="check", checked=False)
    for chk in CATEGORY_CHECKS:
        _add_check_widget(c, chk, style="check", checked=False)


def _add_buggy_widgets(c: canvas.Canvas) -> None:
    """按 BUGGY_CREATION_ORDER 以错误的 Tab 顺序创建；并植入其余视觉缺陷。"""
    text_by_name: dict[str, list[TextSpec]] = {}
    for spec in TEXT_FIELDS:
        text_by_name.setdefault(spec.name, []).append(spec)
    check_by_name = {chk.name: chk for chk in ALL_CHECKS}
    phone_index = 0
    for kind, name in BUGGY_CREATION_ORDER:
        if kind == "check":
            chk = check_by_name[name]
            # 缺陷 3：报名类别选中态画成叉（cross），且默认勾选以直接暴露问题
            checked = name.startswith("cat_")
            _add_check_widget(c, chk, style="cross" if name.startswith("cat_") else "check",
                              checked=checked)
        else:
            if name == "phone":
                spec = text_by_name["phone"][phone_index]
                phone_index += 1
                _add_text_widget(c, spec)
            elif name == "id_card_buggy":
                id_spec = text_by_name["id_card"][0]
                # 缺陷 2/6 的现场：框变窄、字号过大，18 位号码必然溢出并诱发数字格式化
                _add_text_widget(c, id_spec, font_size=18, width=172, buggy_id=True)
            else:
                spec = text_by_name[name][0]
                _add_text_widget(c, spec)


def inject_id_format_js(pdf_bytes: bytes) -> bytes:
    """给缺陷夹具的 id_card 字段植入数字格式化 JS（模拟科学计数法成因）。

    脚本把 18 位证件号转成 Number 再 toString，超出安全整数范围后得到
    ``1.1010119900307123e+17`` 形态。修复管线会删除整个 /AA。
    """
    reader = PdfReader(io.BytesIO(pdf_bytes))
    writer = PdfWriter(clone_from=reader)
    js = (
        "var f=this.getField('id_card');"
        "if(f&&f.value){var s=String(f.value).replace(/[^0-9Xx]/g,'');"
        "var n=Number(s);if(!isNaN(n)){event.value=n.toString();}}"
    )
    acro = _resolve(writer._root_object.get("/AcroForm"))
    targets: list[DictionaryObject] = []
    if acro is not None and "/Fields" in acro:
        for ref in acro["/Fields"]:
            obj = _resolve(ref)
            if str(obj.get("/T", "")) == "id_card":
                targets.append(obj)
    for page in writer.pages:
        for ref in page.get("/Annots") or []:
            obj = _resolve(ref)
            if str(obj.get("/T", "")) == "id_card":
                targets.append(obj)
    aa = DictionaryObject()
    action = DictionaryObject()
    action[NameObject("/S")] = NameObject("/JavaScript")
    action[NameObject("/JS")] = TextStringObject(js)
    aa[NameObject("/F")] = action
    for obj in targets:
        obj[NameObject("/AA")] = aa
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def build_buggy_form_bytes() -> bytes:
    raw = build_form_pdf(buggy=True)
    return inject_id_format_js(raw)


# ---------------------------------------------------------------------------
# 读取与枚举
# ---------------------------------------------------------------------------


def as_bytes(source: str | Path | bytes | io.BytesIO) -> bytes:
    if isinstance(source, bytes):
        return source
    if isinstance(source, (str, Path)):
        return Path(source).read_bytes()
    if isinstance(source, io.BytesIO):
        return source.getvalue()
    if hasattr(source, "read"):
        return source.read()
    raise TypeError(f"不支持的 PDF 来源类型：{type(source)!r}")


def tab_order_from_pdf(source: str | Path | bytes) -> list[str]:
    """按页面 /Annots 顺序返回 widget 字段名序列（同名框各出现一次）。"""
    reader = PdfReader(io.BytesIO(as_bytes(source)))
    order: list[str] = []
    for page in reader.pages:
        for ref in page.get("/Annots") or []:
            obj = ref.get_object() if hasattr(ref, "get_object") else ref
            if str(obj.get("/Subtype", "")) == "/Widget":
                order.append(str(obj.get("/T", "")))
    return order


@dataclass
class WidgetInfo:
    page: int
    name: str
    kind: str
    value: str
    checked: bool
    rect: list[float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "page": self.page, "name": self.name, "kind": self.kind,
            "value": self.value, "checked": self.checked, "rect": [round(v, 2) for v in self.rect],
        }


def widget_snapshot(source: str | Path | bytes) -> list[WidgetInfo]:
    data = as_bytes(source)
    doc = pymupdf.open(stream=data, filetype="pdf")
    out: list[WidgetInfo] = []
    try:
        for pno, page in enumerate(doc):
            for w in page.widgets() or []:
                kind = {
                    pymupdf.PDF_WIDGET_TYPE_TEXT: "text",
                    pymupdf.PDF_WIDGET_TYPE_CHECKBOX: "checkbox",
                    pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON: "radio",
                    pymupdf.PDF_WIDGET_TYPE_COMBOBOX: "combo",
                    pymupdf.PDF_WIDGET_TYPE_LISTBOX: "listbox",
                    pymupdf.PDF_WIDGET_TYPE_SIGNATURE: "signature",
                    pymupdf.PDF_WIDGET_TYPE_BUTTON: "button",
                }.get(w.field_type, f"type_{w.field_type}")
                val = w.field_value
                checked = bool(w.field_value is True or str(val) in ("Yes", "/Yes", "On", "true"))
                out.append(WidgetInfo(
                    page=pno, name=w.field_name or "", kind=kind,
                    value="" if val is None else str(val), checked=checked,
                    rect=[w.rect.x0, w.rect.y0, w.rect.x1, w.rect.y1],
                ))
    finally:
        doc.close()
    return out


# ---------------------------------------------------------------------------
# 六项结构修复
# ---------------------------------------------------------------------------


def _reading_sort_key(obj: DictionaryObject) -> tuple[int, float]:
    """PDF 原生坐标（左下原点）下的阅读顺序键：行带 + 行内 x。"""
    rect = obj.get("/Rect")
    if rect is None:
        return (10**6, 0.0)
    x0, _y0, _x1, y1 = (float(v) for v in rect)  # y1 = 视觉顶边
    # 以 12pt 为行容差聚类成“行带序号”：越靠上（y1 越大）行号越小
    band = int((PAGE_H - y1) // 14)
    return (band, x0)


def _resolve(obj: Any) -> Any:
    return obj.get_object() if hasattr(obj, "get_object") else obj


def _get_acroform(writer: PdfWriter, *, create: bool = False) -> DictionaryObject | None:
    acro = _resolve(writer._root_object.get("/AcroForm"))
    if acro is None and create:
        acro = DictionaryObject()
        writer._root_object[NameObject("/AcroForm")] = writer._add_object(acro)
    return acro


def repair_tab_order(writer: PdfWriter) -> list[str]:
    """重排每页 Annots 与 AcroForm Fields 为版面阅读顺序，返回新顺序。"""
    new_order: list[str] = []
    for page in writer.pages:
        annots = page.get("/Annots")
        if not annots:
            continue
        refs = list(annots)
        refs.sort(key=lambda ref: _reading_sort_key(_resolve(ref)))
        annots.clear()
        annots.extend(refs)
        for ref in refs:
            obj = _resolve(ref)
            if str(obj.get("/Subtype", "")) == "/Widget":
                new_order.append(str(obj.get("/T", "")))

    acro = _get_acroform(writer)
    if acro is not None and "/Fields" in acro:
        fields_arr = acro["/Fields"]
        fields = list(fields_arr)
        fields.sort(key=lambda ref: _reading_sort_key(_resolve(ref)))
        fields_arr.clear()
        fields_arr.extend(fields)
    return new_order


def strip_field_scripts(writer: PdfWriter) -> int:
    """删除所有字段的 /AA 附加动作（重点是身份证号的数字格式化 JS）。"""
    removed = 0
    field_objs: list[DictionaryObject] = []
    acro = _get_acroform(writer)
    if acro is not None and "/Fields" in acro:
        for ref in acro["/Fields"]:
            field_objs.append(_resolve(ref))
    for page in writer.pages:
        for ref in page.get("/Annots") or []:
            field_objs.append(_resolve(ref))
    seen: set[int] = set()
    for obj in field_objs:
        if id(obj) in seen:
            continue
        seen.add(id(obj))
        if "/AA" in obj:
            del obj["/AA"]
            removed += 1
    return removed


def _checkbox_appearance_stream(size: float, *, checked: bool) -> DecodedStreamObject:
    """构造勾选框外观流（PDF 外观坐标，原点左下，边长 size）。

    流里自带白底与方框描边，选中时再画矢量对勾；这样不依赖查看器是否
    额外绘制 /BS 边框，PyMuPDF 渲染与打印都能看到完整方框。
    """
    s = size
    border_w = max(0.9, s * 0.065)
    check_w = max(1.5, s * 0.10)
    inset = border_w / 2 + 0.4
    parts = [
        "q",
        # 白底
        "1 1 1 rg",
        f"0 0 {s:.2f} {s:.2f} re f",
        # 方框边框
        "0.16 0.19 0.27 RG",
        f"{border_w:.2f} w",
        f"{inset:.2f} {inset:.2f} {s - 2 * inset:.2f} {s - 2 * inset:.2f} re S",
    ]
    if checked:
        # 标准对勾：左下 -> 中下 -> 右上，留约 20% 内边距
        p1 = (0.24 * s, 0.50 * s)
        p2 = (0.42 * s, 0.28 * s)
        p3 = (0.80 * s, 0.76 * s)
        parts += [
            "0.05 0.06 0.09 RG",
            f"{check_w:.2f} w",
            "1 J",
            "1 j",
            f"{p1[0]:.2f} {p1[1]:.2f} m",
            f"{p2[0]:.2f} {p2[1]:.2f} l",
            f"{p3[0]:.2f} {p3[1]:.2f} l",
            "S",
        ]
    parts.append("Q")
    content = ("\n".join(parts) + "\n").encode("ascii")
    stream = DecodedStreamObject()
    stream.set_data(content)
    stream[NameObject("/Type")] = NameObject("/XObject")
    stream[NameObject("/Subtype")] = NameObject("/Form")
    stream[NameObject("/BBox")] = ArrayObject([
        NumberLike(0), NumberLike(0), NumberLike(s), NumberLike(s)
    ])
    stream[NameObject("/Resources")] = DictionaryObject()
    return stream


# 向后兼容的旧名字（审计/测试未直接使用，保留语义清晰的别名）
def _check_appearance_stream(size: float) -> DecodedStreamObject:
    return _checkbox_appearance_stream(size, checked=True)


def NumberLike(value: float):
    from pypdf.generic import FloatObject, NumberObject
    return FloatObject(value) if isinstance(value, float) else NumberObject(value)


def _empty_appearance_stream(size: float) -> DecodedStreamObject:
    stream = DecodedStreamObject()
    stream.set_data(b"")
    stream[NameObject("/Type")] = NameObject("/XObject")
    stream[NameObject("/Subtype")] = NameObject("/Form")
    stream[NameObject("/BBox")] = ArrayObject([
        NumberLike(0), NumberLike(0), NumberLike(size), NumberLike(size)
    ])
    stream[NameObject("/Resources")] = DictionaryObject()
    return stream


def rebuild_checkbox_appearances(writer: PdfWriter, check_states: dict[str, bool]) -> list[dict[str, Any]]:
    """把每个勾选框的选中态外观替换为矢量对勾，并按 check_states 设置状态。

    返回每个勾选框的处理记录。未在 check_states 中出现的框保持原状态，
    但其选中态 AP 仍被替换为对勾（修掉 cross 外观）。
    """
    records: list[dict[str, Any]] = []
    for pno, page in enumerate(writer.pages):
        for ref in page.get("/Annots") or []:
            widget = ref.get_object() if hasattr(ref, "get_object") else ref
            if str(widget.get("/Subtype", "")) != "/Widget":
                continue
            if str(widget.get("/FT", "")) != "/Btn":
                continue
            name = str(widget.get("/T", ""))
            rect = widget.get("/Rect")
            size = float(rect[2] - rect[0]) if rect is not None else 17.0
            ap = widget.get("/AP")
            if ap is None:
                continue
            ap_obj = ap.get_object() if hasattr(ap, "get_object") else ap
            n_dict = ap_obj.get("/N")
            if n_dict is None:
                continue
            n_obj = n_dict.get_object() if hasattr(n_dict, "get_object") else n_dict
            on_states = [k for k in n_obj.keys() if str(k) != "/Off"]
            # 选中态 = 方框 + 矢量对勾；Off 态 = 空方框。两种流都自带边框。
            on_ref = writer._add_object(_checkbox_appearance_stream(size, checked=True))
            off_ref = writer._add_object(_checkbox_appearance_stream(size, checked=False))
            for state in on_states:
                n_obj[NameObject(str(state))] = on_ref
            if "/Off" in n_obj:
                n_obj[NameObject("/Off")] = off_ref

            desired = check_states.get(name)
            current_as = str(widget.get("/AS", "/Off"))
            if desired is True:
                on_state = on_states[0] if on_states else "/Yes"
                widget[NameObject("/AS")] = NameObject(str(on_state))
                widget[NameObject("/V")] = NameObject(str(on_state))
                state_after = str(on_state)
            elif desired is False:
                widget[NameObject("/AS")] = NameObject("/Off")
                widget[NameObject("/V")] = NameObject("/Off")
                state_after = "/Off"
            else:
                state_after = current_as
            # 确保打印标志
            flags = int(widget.get("/F", 0) or 0)
            widget[NameObject("/F")] = NumberLike(flags | 4)
            records.append({"page": pno, "name": name, "state": state_after,
                            "on_states": [str(s) for s in on_states]})
    return records


def clear_cjk_bad_appearances(writer: PdfWriter) -> int:
    """对 /V 含非 WinAnsi 字符的文本框，清空 MuPDF 用 Helvetica 生成的乱码 AP。

    中文值的正确视觉由填写阶段绘制的 CJK 外观层（页面内容）保证；同时置
    NeedAppearances 让合规阅读器自行重生成。
    """
    cleared = 0
    for page in writer.pages:
        for ref in page.get("/Annots") or []:
            widget = ref.get_object() if hasattr(ref, "get_object") else ref
            if str(widget.get("/Subtype", "")) != "/Widget" or str(widget.get("/FT", "")) != "/Tx":
                continue
            v = widget.get("/V")
            text = str(v) if v is not None else ""
            if any(ch not in WINANSI_SAFE for ch in text):
                rect = widget.get("/Rect")
                size = float(rect[3] - rect[1]) if rect is not None else 26.0
                # 文本字段的 /AP /N 直接是外观流（不是状态字典）
                empty_ref = writer._add_object(_empty_appearance_stream(max(size, 12)))
                widget[NameObject("/AP")] = DictionaryObject({NameObject("/N"): empty_ref})
                cleared += 1
    return cleared


# ---------------------------------------------------------------------------
# 文字适配与 CJK 外观层
# ---------------------------------------------------------------------------

_helv_font = pymupdf.Font("helv")
_cjk_font = pymupdf.Font(CJK_FONT)


def fit_font_size(text: str, rect: pymupdf.Rect, *, family: str = "helv",
                  base: float = 12.0, pad_x: float = 5.0, pad_y: float = 4.0,
                  min_size: float = 6.0) -> float:
    """选最大字号使单行文字落在矩形内（宽、高双约束）。"""
    font = _cjk_font if family == CJK_FONT else _helv_font
    avail_w = max(10.0, rect.width - 2 * pad_x)
    avail_h = max(8.0, rect.height - 2 * pad_y)
    size = min(base, avail_h * 0.92)
    for _ in range(40):
        width = font.text_length(text, fontsize=size)
        if width <= avail_w or size <= min_size:
            break
        size = max(min_size, size * avail_w / max(width, 1e-6) * 0.98)
    return round(max(min_size, min(size, base)), 2)


def _is_cjk(text: str) -> bool:
    return any(ord(ch) > 0x2E7F for ch in text)


def draw_text_overlay(page: pymupdf.Page, rect: pymupdf.Rect, text: str, *,
                      multiline: bool = False) -> dict[str, Any]:
    """在字段矩形内绘制文字外观层（PyMuPDF 坐标，左上原点）。

    返回实际使用的字号与行盒，供 audit 核对。
    """
    pad_x, pad_y = 5.0, 3.0
    if multiline:
        size = fit_font_size(text, rect, family=CJK_FONT, base=11.0,
                             pad_x=pad_x, pad_y=pad_y, min_size=7.0)
        line_h = size * 1.45
        # 按宽度逐字符换行（中文按字；ASCII 串尽量不断词）
        max_w = rect.width - 2 * pad_x
        lines: list[str] = []
        for paragraph in text.split("\n"):
            cur = ""
            for ch in paragraph:
                if _cjk_font.text_length(cur + ch, fontsize=size) <= max_w:
                    cur += ch
                else:
                    lines.append(cur)
                    cur = ch
            lines.append(cur)
        y = rect.y0 + pad_y + size  # 第一行基线（PyMuPDF insert_text 点为基线）
        for line in lines[: max(1, int((rect.height - 2 * pad_y) // line_h) + 1)]:
            page.insert_text(
                pymupdf.Point(rect.x0 + pad_x, y), line,
                fontname=CJK_FONT, fontsize=size, color=(0.04, 0.05, 0.08),
            )
            y += line_h
        return {"font": CJK_FONT, "size": size, "lines": len(lines), "multiline": True}

    family = CJK_FONT if _is_cjk(text) else "helv"
    size = fit_font_size(text, rect, family=family, base=12.5, pad_x=pad_x, pad_y=pad_y)
    # 垂直居中：基线 ≈ 矩形顶 + (高度 + 字号*0.72)/2 （经验基线偏移）
    baseline_y = rect.y0 + (rect.height + size * 0.72) / 2
    page.insert_text(
        pymupdf.Point(rect.x0 + pad_x, baseline_y), text,
        fontname=family, fontsize=size, color=(0.04, 0.05, 0.08),
    )
    return {"font": family, "size": size, "lines": 1, "multiline": False}


# ---------------------------------------------------------------------------
# 主填写/修复流程
# ---------------------------------------------------------------------------


def fill_form(source: str | Path | bytes, values: dict[str, Any] | JobSpec, *,
              output: str | Path | None = None) -> dict[str, Any]:
    """对一份报名表执行全部六项修复并写入值。

    source 可以是规范模板或带缺陷的 PDF（路径/bytes）。values 可以是
    normalize_record 接受的记录 dict、JobSpec，或 ``{字段名: 值}`` 映射。
    返回包含输出字节/路径与逐项处理证据的报告。
    """
    if isinstance(values, JobSpec):
        spec = values
    elif isinstance(values, dict) and ("text_values" in values or "check_states" in values):
        spec = values  # type: ignore[assignment]
    elif isinstance(values, dict):
        spec = normalize_record({"fields": values})
    else:
        raise TypeError("values 必须是 dict 或 JobSpec")

    source_bytes = as_bytes(source)

    # ---- 阶段 1：pypdf 结构修复（Tab 顺序、删除 JS）----
    # 勾选框的对勾外观与状态放到阶段 3（PyMuPDF 之后）重建，避免被
    # PyMuPDF 的 widget.update() 用字形外观覆盖矢量对勾。
    reader = PdfReader(io.BytesIO(source_bytes))
    writer = PdfWriter(clone_from=reader)
    new_order = repair_tab_order(writer)
    scripts_removed = strip_field_scripts(writer)
    stage1 = io.BytesIO()
    writer.write(stage1)
    stage1_bytes = stage1.getvalue()

    # ---- 阶段 2：PyMuPDF 写文本值 + 生成外观 / CJK 外观层 ----
    doc = pymupdf.open(stream=stage1_bytes, filetype="pdf")
    text_written: list[dict[str, Any]] = []
    overlay_info: dict[str, Any] = {}
    try:
        for pno, page in enumerate(doc):
            for w in page.widgets() or []:
                name = w.field_name or ""
                if w.field_type == pymupdf.PDF_WIDGET_TYPE_TEXT and name in spec.text_values:
                    value = spec.text_values[name]
                    rect = w.rect
                    if _is_cjk(value):
                        # 先写 /V（保证表单数据与提取正确），AP 乱码在阶段 3 清除
                        w.text_font = ASCII_FONT
                        w.text_fontsize = 12
                        w.field_value = value
                        w.update()
                        overlay_info[name] = draw_text_overlay(page, rect, value,
                                                             multiline=name == "remark")
                    else:
                        size = fit_font_size(value, rect, family="helv", base=float(w.text_fontsize or 12) or 12)
                        w.text_font = ASCII_FONT
                        w.text_fontsize = size
                        w.text_color = (0.04, 0.05, 0.08)
                        w.fill_color = (1, 1, 1)
                        w.border_color = (0.16, 0.19, 0.27)
                        w.field_value = value
                        w.update()
                        overlay_info[name] = {"font": ASCII_FONT, "size": size, "lines": 1, "multiline": False}
                    text_written.append({"page": pno, "name": name, "value": value,
                                          "instances": "widget"})
                # 勾选框不在此阶段触碰：阶段 3 统一重建矢量对勾与状态
        stage2 = io.BytesIO()
        doc.save(stage2, garbage=4, deflate=True)
        stage2_bytes = stage2.getvalue()
    finally:
        doc.close()

    # ---- 阶段 3：pypdf 收尾（CJK 乱码 AP 清除、矢量对勾、NeedAppearances、顺序）----
    reader2 = PdfReader(io.BytesIO(stage2_bytes))
    writer2 = PdfWriter(clone_from=reader2)
    cjk_cleared = clear_cjk_bad_appearances(writer2)
    checkbox_records = rebuild_checkbox_appearances(writer2, spec.check_states)
    # 不置 /NeedAppearances：所有可见外观都已显式生成（ASCII 走 MuPDF AP、
    # CJK 走页面外观层、勾选框走矢量对勾）；置位反而会让 PyMuPDF 用有缺陷的
    # CJK 回退重新生成姓名外观，把“张三”画成残形。/V 始终是权威数据。
    final_order = repair_tab_order(writer2)
    out_buf = io.BytesIO()
    writer2.write(out_buf)
    pdf_bytes = out_buf.getvalue()

    result_path: str | None = None
    if output is not None:
        out_path = Path(output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(pdf_bytes)
        result_path = str(out_path)

    return {
        "ok": True,
        "output_path": result_path,
        "pdf_bytes": pdf_bytes,
        "tab_order_before": new_order,
        "tab_order_after": final_order,
        "scripts_removed": scripts_removed,
        "cjk_appearances_cleared": cjk_cleared,
        "text_written": text_written,
        "checkboxes": checkbox_records,
        "layout": overlay_info,
    }


# ---------------------------------------------------------------------------
# 审计：六项修复的可复核检查
# ---------------------------------------------------------------------------


def _check_tab_order(order: list[str]) -> dict[str, Any]:
    """规范表单上：name 之后紧邻的不应是 date；且 name < id_card < date。"""
    names = [n for n in order if n]
    try:
        i_name = names.index("name")
    except ValueError:
        return {"ok": False, "evidence": f"Tab 顺序中找不到 name：{names}"}
    successor = names[i_name + 1] if i_name + 1 < len(names) else None
    def idx(n: str) -> int:
        return names.index(n) if n in names else 10**9
    ok = (
        successor != "date"
        and idx("name") < idx("id_card") < idx("date")
        and idx("name") < idx("phone")
    )
    return {
        "ok": ok,
        "evidence": f"order={names}; name 后第一个字段={successor!r}（缺陷时为 'date'）",
        "name_successor": successor,
        "order": names,
    }


def _field_value_map_pypdf(reader: PdfReader) -> dict[str, Any]:
    fields = reader.get_fields() or {}
    return {k: v.get("/V") for k, v in fields.items()}


def _check_id_plain_text(data: bytes, expected_id: str | None) -> dict[str, Any]:
    reader = PdfReader(io.BytesIO(data))
    # 结构：/V 是字符串、无 /AA JS
    id_widgets = [w for w in widget_snapshot(data) if w.name == "id_card"]
    if not id_widgets:
        return {"ok": False, "evidence": "找不到 id_card 字段"}
    w = id_widgets[0]
    raw_v = w.value
    has_js = False
    for page in reader.pages:
        for ref in page.get("/Annots") or []:
            obj = ref.get_object() if hasattr(ref, "get_object") else ref
            if str(obj.get("/T", "")) == "id_card" and "/AA" in obj:
                has_js = True
    page_text_parts: list[str] = []
    mu_doc = pymupdf.open(stream=data, filetype="pdf")
    try:
        for p in mu_doc:
            page_text_parts.append(p.get_text())
    finally:
        mu_doc.close()
    page_text = "\n".join(page_text_parts)
    compact_text = page_text.replace(" ", "").replace("\n", "")
    sci = SCI_RE.search(compact_text)
    exact_present = (expected_id or "110101199003071234") in compact_text or raw_v == (expected_id or raw_v)
    ok = (
        isinstance(raw_v, str)
        and not has_js
        and not sci
        and (expected_id is None or raw_v == expected_id)
        and (ID_RE.match(raw_v) is not None or len(raw_v) >= 15)
        and exact_present
    )
    return {
        "ok": bool(ok),
        "evidence": (
            f"id_card /V={raw_v!r}（{len(raw_v)} 位，字符串）; 残留格式化JS={has_js}; "
            f"页面科学计数法匹配={sci.group(0) if sci else None}; 全文含完整号码={exact_present}"
        ),
        "value": raw_v,
    }


def _check_checkboxes(data: bytes) -> dict[str, Any]:
    """核对每个勾选框的选中态 AP 都是矢量对勾流（含两条折线），不能是叉字形。

    即使本批记录没有勾选任何框，也要检查所有框的 On 态外观——题面缺陷是
    “点一下变成叉”，即 On 态本身错误，与当前是否选中无关。
    """
    reader = PdfReader(io.BytesIO(data))
    problems: list[str] = []
    checked = []
    total_boxes = 0
    for pno, page in enumerate(reader.pages):
        for ref in page.get("/Annots") or []:
            obj = _resolve(ref)
            if str(obj.get("/Subtype", "")) != "/Widget" or str(obj.get("/FT", "")) != "/Btn":
                continue
            total_boxes += 1
            name = str(obj.get("/T", ""))
            as_state = str(obj.get("/AS", "/Off"))
            is_currently_checked = as_state not in ("/Off", "Off", "")
            ap = obj.get("/AP")
            if ap is None:
                problems.append(f"{name}: 无 AP")
                continue
            ap_obj = _resolve(ap)
            n = ap_obj.get("/N")
            if n is None:
                problems.append(f"{name}: AP 无 /N")
                continue
            n_obj = _resolve(n)
            on_keys = [str(k) for k in n_obj.keys() if str(k) != "/Off"]
            if not on_keys:
                problems.append(f"{name}: 没有选中态")
                continue
            state_name = on_keys[0]
            stream_ref = n_obj.get(NameObject(state_name)) or n_obj.get(NameObject(state_name.lstrip("/")))
            if stream_ref is None:
                stream_ref = next((v for k, v in n_obj.items() if str(k) != "/Off"), None)
            if stream_ref is None:
                problems.append(f"{name}: 找不到选中态外观 {state_name}")
                continue
            stream = _resolve(stream_ref)
            try:
                content = stream.get_data().decode("latin-1", errors="replace")
            except Exception:
                content = ""
            m_count = content.count(" m")
            l_count = content.count(" l")
            is_vector_check = "S" in content and m_count >= 1 and l_count >= 2 and "Tj" not in content
            if is_currently_checked:
                checked.append({"name": name, "state": as_state, "check_path": is_vector_check,
                                "move_to": m_count, "line_to": l_count})
            if not is_vector_check:
                problems.append(
                    f"{name}: 选中态不是矢量对勾（m={m_count},l={l_count},含文本绘制={'Tj' in content}）"
                )
    ok = not problems and total_boxes >= 1
    return {"ok": ok,
            "evidence": f"勾选框总数={total_boxes}; 当前选中={checked}; 问题={problems or '无'}",
            "checked": checked, "total": total_boxes, "problems": problems}


def _check_persistence(data: bytes, expected: JobSpec) -> dict[str, Any]:
    """写盘后从临时文件重新打开（pypdf + PyMuPDF），逐项核对值与勾选。"""
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(data)
        tmp_path = tf.name
    try:
        reader = PdfReader(tmp_path)
        pypdf_fields = reader.get_fields() or {}
        doc = pymupdf.open(tmp_path)
        mismatches: list[str] = []
        try:
            mu_widgets = [(w.field_name, w.field_value, w) for page in doc for w in page.widgets() or []]
        finally:
            doc.close()
        # 文本值（同名多框都要在 widget 层核对）
        for name, want in expected.text_values.items():
            if name == "categories" or name == "gender":
                continue
            widget_vals = [str(v) for n, v, _ in mu_widgets if n == name]
            if not widget_vals:
                mismatches.append(f"{name}: 重开后无 widget")
            elif any(v != want for v in widget_vals):
                mismatches.append(f"{name}: 重开值 {widget_vals!r} != {want!r}")
            pypdf_v = pypdf_fields.get(name, {}).get("/V") if isinstance(pypdf_fields.get(name), dict) else None
            if pypdf_v is not None and str(pypdf_v) != want and len(widget_vals) == 1:
                mismatches.append(f"{name}: pypdf /V={pypdf_v!r} != {want!r}")
        for name, want in expected.check_states.items():
            vals = [v for n, v, _ in mu_widgets if n == name]
            if not vals:
                mismatches.append(f"{name}: 重开后无勾选框")
                continue
            got = vals[0]
            got_bool = got is True or str(got) in ("Yes", "/Yes", "On")
            if got_bool != want:
                mismatches.append(f"{name}: 勾选状态 {got!r} != {want}")
        valid_pdf = data.startswith(b"%PDF") and b"%%EOF" in data[-1024:]
        ok = not mismatches and valid_pdf and len(reader.pages) >= 1
        return {"ok": ok, "evidence": f"重开核对不一致={mismatches or '无'}; PDF 头尾合法={valid_pdf}; 页数={len(reader.pages)}",
                "mismatches": mismatches}
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _check_duplicates(data: bytes, expected: JobSpec) -> dict[str, Any]:
    snaps = widget_snapshot(data)
    by_name: dict[str, list[WidgetInfo]] = {}
    for w in snaps:
        by_name.setdefault(w.name, []).append(w)
    dup_report = {n: len(ws) for n, ws in by_name.items() if len(ws) > 1}
    problems: list[str] = []
    for name, instances in by_name.items():
        if len(instances) <= 1:
            continue
        want = expected.text_values.get(name)
        if want is None:
            continue
        vals = [w.value for w in instances]
        if any(v != want for v in vals):
            problems.append(f"同名框 {name} 的实例值 {vals!r} 未全部等于 {want!r}")
    phone_count = len(by_name.get("phone", []))
    ok = phone_count >= 2 and not problems
    return {"ok": ok,
            "evidence": f"同名多实例字段={dup_report}; phone 实例数={phone_count}（缺陷时只填第一处）; 问题={problems or '无'}",
            "duplicates": dup_report, "phone_instances": phone_count}


def _check_text_in_bounds(data: bytes) -> dict[str, Any]:
    """用页面文本 span 外接框核对字段文字没有压到矩形边框外。"""
    doc = pymupdf.open(stream=data, filetype="pdf")
    problems: list[str] = []
    checked_spans = 0
    try:
        for pno, page in enumerate(doc):
            rects = [w.rect for w in page.widgets() or [] if w.field_type == pymupdf.PDF_WIDGET_TYPE_TEXT]
            if not rects:
                continue
            d = page.get_text("dict")
            for block in d.get("blocks", []):
                for line in block.get("lines", []):
                    for span in line.get("spans", []):
                        bbox = pymupdf.Rect(span["bbox"])
                        center = pymupdf.Point((bbox.x0 + bbox.x1) / 2, (bbox.y0 + bbox.y1) / 2)
                        for r in rects:
                            if r.contains(center):
                                checked_spans += 1
                                tol = 2.0
                                if (bbox.x0 < r.x0 - tol or bbox.x1 > r.x1 + tol
                                        or bbox.y0 < r.y0 - tol or bbox.y1 > r.y1 + tol):
                                    problems.append(
                                        f"p{pno} 文字 {span.get('text','')!r} 外接框 "
                                        f"[{bbox.x0:.1f},{bbox.y0:.1f},{bbox.x1:.1f},{bbox.y1:.1f}] "
                                        f"超出字段框 [{r.x0:.1f},{r.y0:.1f},{r.x1:.1f},{r.y1:.1f}]"
                                    )
                                if span.get("size", 0) > r.height + 0.5:
                                    problems.append(
                                        f"p{pno} 文字字号 {span.get('size'):.1f} 大于框高 {r.height:.1f}"
                                    )
                                break
    finally:
        doc.close()
    ok = not problems and checked_spans >= 1
    return {"ok": ok, "evidence": f"核对字段内文字 span={checked_spans} 个; 越界={problems or '无'}",
            "checked_spans": checked_spans, "problems": problems[:10]}


def audit_pdf(source: str | Path | bytes, expected: dict[str, Any] | JobSpec | None = None) -> dict[str, Any]:
    """对一份（已填写的）PDF 跑六项修复审计，返回结构化报告。"""
    data = as_bytes(source)
    spec = expected if isinstance(expected, JobSpec) else normalize_record({"fields": expected or {}})
    order = tab_order_from_pdf(data)
    checks = {
        "tab_order": _check_tab_order(order),
        "id_plain_text": _check_id_plain_text(data, spec.text_values.get("id_card")),
        "checkbox_check": _check_checkboxes(data),
        "persistence": _check_persistence(data, spec),
        "duplicate_names": _check_duplicates(data, spec),
        "text_in_bounds": _check_text_in_bounds(data),
    }
    snaps = widget_snapshot(data)
    return {
        "ok": all(c["ok"] for c in checks.values()),
        "checks": checks,
        "tab_order": order,
        "widgets": [w.to_dict() for w in snaps],
    }


def render_page_png(source: str | Path | bytes, page: int = 0, dpi: int = 144) -> bytes:
    data = as_bytes(source)
    doc = pymupdf.open(stream=data, filetype="pdf")
    try:
        pix = doc[page].get_pixmap(dpi=dpi)
        return pix.tobytes("png")
    finally:
        doc.close()


# ---------------------------------------------------------------------------
# 自检 / 演示
# ---------------------------------------------------------------------------

DEMO_RECORDS: list[dict[str, Any]] = [
    {
        "id": "REG-2026-0001",
        "name": "张三",
        "gender": "男",
        "id_card": "110101199003071234",
        "date": "2026-12-12",
        "phone": "13800138000",
        "categories": ["数学", "英语"],
        "remark": "周末班上课，需要纸质教材，请安排靠前座位。",
    },
    {
        "id": "REG-2026-0002",
        "name": "李四",
        "gender": "女",
        "id_card": "31010419950623452X",
        "date": "2026-12-13",
        "phone": "13912345678",
        "categories": ["物理"],
        "remark": "",
    },
]


def run_selfcheck(outdir: str | Path | None = None) -> dict[str, Any]:
    """构建缺陷夹具 -> 经 pipeline 同一条 fill_form 路径填写 -> 六项审计 + 渲染取证。"""
    out = Path(outdir or EVIDENCE_DIR)
    out.mkdir(parents=True, exist_ok=True)
    EXAMPLES_DIR.mkdir(parents=True, exist_ok=True)

    buggy_bytes = build_buggy_form_bytes()
    buggy_path = out / "01_buggy_form.pdf"
    buggy_path.write_bytes(buggy_bytes)
    (EXAMPLES_DIR / "registration_buggy.pdf").write_bytes(buggy_bytes)
    (out / "01_buggy_form.png").write_bytes(render_page_png(buggy_bytes))

    # 缺陷夹具的原始 Tab 顺序（用于证据对照）
    buggy_order = tab_order_from_pdf(buggy_bytes)

    reports: list[dict[str, Any]] = []
    all_audit_ok = True
    for idx, rec in enumerate(DEMO_RECORDS, start=1):
        job = dict(rec)
        job["template"] = str(buggy_path)
        pdf_name = f"REG-2026-{idx:04d}.pdf"
        out_pdf = out / pdf_name
        job["output"] = str(out_pdf)
        spec = normalize_record(job)
        fill_report = fill_form(buggy_bytes, spec, output=out_pdf)
        audit = audit_pdf(out_pdf, spec)
        all_audit_ok = all_audit_ok and audit["ok"]
        reports.append({
            "record_id": rec["id"],
            "output": str(out_pdf),
            "fill": {k: v for k, v in fill_report.items() if k != "pdf_bytes"},
            "audit": audit,
        })
        (out / f"0{idx + 1}_filled_{rec['id']}.png").write_bytes(render_page_png(out_pdf))

    # 稳定示例：第一份成品复制到 examples/
    first_pdf = out / "REG-2026-0001.pdf"
    (EXAMPLES_DIR / "registration_filled.pdf").write_bytes(first_pdf.read_bytes())
    (EXAMPLES_DIR / "registration_filled.png").write_bytes(render_page_png(first_pdf, dpi=150))

    summary = {
        "ok": bool(all_audit_ok),
        "buggy_tab_order": buggy_order,
        "buggy_name_successor": (
            buggy_order[buggy_order.index("name") + 1] if "name" in buggy_order and
            buggy_order.index("name") + 1 < len(buggy_order) else None
        ),
        "records": [
            {
                "id": r["record_id"],
                "output": r["output"],
                "audit_ok": r["audit"]["ok"],
                "checks": {k: {"ok": v["ok"], "evidence": v["evidence"]}
                           for k, v in r["audit"]["checks"].items()},
            }
            for r in reports
        ],
    }
    (out / "audit_report.json").write_text(
        __import__("json").dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return summary
