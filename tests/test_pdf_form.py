# -*- coding: utf-8 -*-
"""PDF 报名表六项修复的行为契约测试。

这些测试直接构造题面描述的缺陷夹具（Tab 乱序、身份证数字格式化、叉号勾选、
同名双框、窄框大字号），再走 web.pipeline 的同一填写/修复路径，用 pypdf 与
PyMuPDF 双引擎核对结构、值、外观与版面边界。
"""

from __future__ import annotations

import copy
import io
import json
from pathlib import Path

import pytest
from pypdf import PdfReader

from web import pipeline
from web.pdf_form import (
    DEMO_RECORDS,
    build_buggy_form_bytes,
    build_form_pdf,
    fill_form,
    normalize_record,
    render_page_png,
    run_selfcheck,
    tab_order_from_pdf,
    widget_snapshot,
    audit_pdf,
)


@pytest.fixture(scope="module")
def buggy_pdf() -> bytes:
    return build_buggy_form_bytes()


def _demo_spec(**overrides):
    rec = dict(DEMO_RECORDS[0])
    rec.update(overrides)
    return normalize_record(rec)


# ---------------------------------------------------------------------------
# 接口约定
# ---------------------------------------------------------------------------


def test_api_surface():
    for name in ("prepare", "process", "reset"):
        assert callable(getattr(pipeline, name))
    assert pipeline.reset() is None
    assert pipeline.prepare([{"id": 1}])["items"] == 1


def test_empty_batch():
    assert pipeline.process([]) == []
    assert pipeline.process(None) == []


def test_output_count_and_schema(tmp_path):
    records = [
        {"id": "A", "name": "张三", "id_card": "110101199003071234", "phone": "13800138000",
         "date": "2026-12-12", "gender": "男", "categories": ["数学"]},
        {"id": "B", "name": "李四", "id_card": "31010419950623452X", "phone": "13912345678",
         "date": "2026-12-13", "gender": "女", "categories": ["物理", "英语"]},
    ]
    outs = pipeline.process(records, {"output_dir": str(tmp_path)})
    assert len(outs) == 2
    for out in outs:
        assert out["ok"] is True, out
        assert set(out["fixes"]) == {
            "tab_order", "id_plain_text", "checkbox_check",
            "persistence", "duplicate_names", "text_in_bounds",
        }
        assert Path(out["output_path"]).exists()


def test_dirty_record_is_caught_and_keeps_length(tmp_path):
    batch = [
        {"id": "good", "name": "王五", "id_card": "110101199003071234", "phone": "13800138000",
         "date": "2026-12-12"},
        {"id": "bad", "template": "/nonexistent/no-such-form.pdf", "name": "赵六"},
        "not-a-dict",
    ]
    outs = pipeline.process(batch, {"output_dir": str(tmp_path)})
    assert len(outs) == 3
    assert outs[0]["ok"] is True
    assert outs[1]["ok"] is False and "error" in outs[1]
    assert outs[2]["ok"] is False


def test_inputs_not_mutated(tmp_path):
    records = [dict(DEMO_RECORDS[0])]
    snapshot = copy.deepcopy(records)
    pipeline.process(records, {"output_dir": str(tmp_path)})
    assert records == snapshot


def test_determinism_and_reset_isolation(tmp_path):
    records = [dict(DEMO_RECORDS[0]), dict(DEMO_RECORDS[1])]
    d1, d2 = tmp_path / "run1", tmp_path / "run2"
    a = pipeline.process(copy.deepcopy(records), {"output_dir": str(d1)})
    pipeline.reset()
    b = pipeline.process(copy.deepcopy(records), {"output_dir": str(d2)})
    sig = lambda outs: [
        {"fixes": o["fixes"], "tab_order": o["tab_order"],
         "fields_written": o["fields_written"], "checkboxes": o["checkboxes"]}
        for o in outs
    ]
    assert sig(a) == sig(b)
    assert all(o["ok"] for o in b)


# ---------------------------------------------------------------------------
# 六项缺陷逐条验证（缺陷夹具 -> 修复管线）
# ---------------------------------------------------------------------------


def test_buggy_fixture_reproduces_tab_jump(buggy_pdf):
    order = tab_order_from_pdf(buggy_pdf)
    i = order.index("name")
    assert order[i + 1] == "date", f"缺陷夹具应复现 name 后跳到 date，实际顺序 {order}"


def test_six_fixes_end_to_end(buggy_pdf, tmp_path):
    out_pdf = tmp_path / "fixed.pdf"
    spec = _demo_spec()
    report = fill_form(buggy_pdf, spec, output=out_pdf)
    assert report["ok"]
    assert report["scripts_removed"] >= 1  # 身份证字段的 /AA JS 被删

    audit = audit_pdf(out_pdf, spec)
    assert audit["ok"], json.dumps(audit["checks"], ensure_ascii=False, indent=2)

    for key, check in audit["checks"].items():
        assert check["ok"], f"{key} 未通过：{check['evidence']}"


def test_fix1_tab_order_restored(buggy_pdf, tmp_path):
    out = tmp_path / "tab.pdf"
    spec = _demo_spec()
    fill_form(buggy_pdf, spec, output=out)
    order = tab_order_from_pdf(out)
    assert order.index("name") < order.index("gender_male")
    assert order.index("name") < order.index("id_card") < order.index("date")
    assert order[order.index("name") + 1] != "date"


def test_fix2_id_card_is_plain_string_no_scientific(buggy_pdf, tmp_path):
    out = tmp_path / "id.pdf"
    idno = "110101199003071234"
    spec = _demo_spec(id_card=idno)
    fill_form(buggy_pdf, spec, output=out)

    reader = PdfReader(str(out))
    fields = reader.get_fields()
    # pypdf 名称字典里 id_card 的 /V 必须是完整字符串
    assert str(fields["id_card"]["/V"]) == idno
    assert len(str(fields["id_card"]["/V"])) == 18
    # 字段上不再有 JS 格式动作
    for page in reader.pages:
        for ref in page["/Annots"]:
            obj = ref.get_object()
            if str(obj.get("/T")) == "id_card":
                assert "/AA" not in obj

    snaps = [w for w in widget_snapshot(out) if w.name == "id_card"]
    assert len(snaps) == 1 and snaps[0].value == idno

    import pymupdf
    doc = pymupdf.open(str(out))
    text = "".join(p.get_text() for p in doc)
    doc.close()
    assert idno in text.replace(" ", "").replace("\n", "")
    assert "e+" not in text.lower().replace(" ", "") and "e-" not in text.lower().replace(" ", "")


@pytest.mark.parametrize("idno", ["110101199003071234", "31010419950623452X", "110101199001011234"])
def test_fix2_various_ids_keep_digits(buggy_pdf, tmp_path, idno):
    out = tmp_path / f"id_{idno[-4:]}.pdf"
    spec = _demo_spec(id_card=idno)
    fill_form(buggy_pdf, spec, output=out)
    audit = audit_pdf(out, spec)
    assert audit["checks"]["id_plain_text"]["ok"], audit["checks"]["id_plain_text"]["evidence"]


def test_fix3_checkbox_is_vector_check_not_cross(buggy_pdf, tmp_path):
    out = tmp_path / "cb.pdf"
    spec = _demo_spec(categories=["数学", "英语"])  # 英语在缺陷夹具里是 cross 且勾选
    fill_form(buggy_pdf, spec, output=out)
    audit = audit_pdf(out, spec)
    cb = audit["checks"]["checkbox_check"]
    assert cb["ok"], cb["evidence"]
    names = {c["name"]: c for c in cb["checked"]}
    assert names["cat_eng"]["check_path"] is True
    assert names["cat_math"]["check_path"] is True
    # 状态正确：数学/英语勾选，物理未勾；性别男勾、女不勾
    snaps = {w.name: w for w in widget_snapshot(out)}
    assert snaps["cat_math"].checked and snaps["cat_eng"].checked
    assert not snaps["cat_phys"].checked
    assert snaps["gender_male"].checked and not snaps["gender_female"].checked


def test_fix4_save_reopen_persists_all(buggy_pdf, tmp_path):
    out = tmp_path / "persist.pdf"
    spec = _demo_spec()
    fill_form(buggy_pdf, spec, output=out)
    # 模拟“保存之后再打开”：全新 reader 从磁盘读
    audit = audit_pdf(str(out), spec)
    assert audit["checks"]["persistence"]["ok"], audit["checks"]["persistence"]["evidence"]
    reader = PdfReader(str(out))
    assert len(reader.pages) == 1
    assert out.read_bytes().startswith(b"%PDF")
    assert b"%%EOF" in out.read_bytes()[-1024:]


def test_fix5_duplicate_named_boxes_both_filled(buggy_pdf, tmp_path):
    out = tmp_path / "dup.pdf"
    phone = "13800138000"
    spec = _demo_spec(phone=phone)
    fill_form(buggy_pdf, spec, output=out)
    phones = [w for w in widget_snapshot(out) if w.name == "phone"]
    assert len(phones) == 2, f"同一页应有两个 phone widget，实际 {len(phones)}"
    assert all(w.value == phone for w in phones)
    audit = audit_pdf(out, spec)
    assert audit["checks"]["duplicate_names"]["ok"], audit["checks"]["duplicate_names"]["evidence"]


def test_fix6_text_stays_inside_borders(buggy_pdf, tmp_path):
    out = tmp_path / "bounds.pdf"
    spec = _demo_spec()  # 含被故意窄化/放大的身份证框
    fill_form(buggy_pdf, spec, output=out)
    audit = audit_pdf(out, spec)
    assert audit["checks"]["text_in_bounds"]["ok"], audit["checks"]["text_in_bounds"]["evidence"]


def test_chinese_name_value_and_overlay(buggy_pdf, tmp_path):
    out = tmp_path / "name.pdf"
    spec = _demo_spec(name="张三")
    fill_form(buggy_pdf, spec, output=out)
    # 表单数据层是正确的 Unicode 字符串
    fields = PdfReader(str(out)).get_fields()
    assert str(fields["name"]["/V"]) == "张三"
    # 页面外观层（CJK 字体绘制）能提取出姓名
    import pymupdf
    doc = pymupdf.open(str(out))
    text = doc[0].get_text()
    png = render_page_png(out)
    doc.close()
    assert "张三" in text.replace(" ", "")
    assert png[:8] == b"\x89PNG\r\n\x1a\n"


def test_flat_chinese_keys_via_pipeline(tmp_path):
    records = [{
        "姓名": "王小明", "性别": "男", "身份证号": "110101199003071234",
        "报名日期": "2026-12-12", "联系电话": "13700001111",
        "报名类别": ["数学", "物理"], "备注": "无",
    }]
    outs = pipeline.process(records, {"output_dir": str(tmp_path)})
    assert outs[0]["ok"], outs[0].get("audit_evidence")
    spec = normalize_record(records[0])
    assert spec.text_values["name"] == "王小明"
    assert spec.text_values["id_card"] == "110101199003071234"
    assert spec.check_states["cat_math"] and spec.check_states["cat_phys"]
    assert spec.check_states["gender_male"]


def test_canonical_template_fills_cleanly(tmp_path):
    tpl = tmp_path / "canonical.pdf"
    tpl.write_bytes(build_form_pdf(tpl))
    spec = normalize_record({
        "name": "张三", "gender": "男", "id_card": "110101199003071234",
        "date": "2026-12-12", "phone": "13800138000", "categories": ["英语"],
    })
    out = tmp_path / "canonical_filled.pdf"
    fill_form(tpl.read_bytes(), spec, output=out)
    audit = audit_pdf(out, spec)
    assert audit["ok"], json.dumps(audit["checks"], ensure_ascii=False)


def test_selftest_writes_evidence_and_passes(tmp_path):
    summary = run_selfcheck(tmp_path)
    assert summary["ok"] is True
    assert summary["buggy_name_successor"] == "date"
    assert (tmp_path / "audit_report.json").exists()
    assert (tmp_path / "01_buggy_form.pdf").exists()
    assert (tmp_path / "REG-2026-0001.pdf").exists()
    assert (tmp_path / "01_buggy_form.png").exists()
    report = json.loads((tmp_path / "audit_report.json").read_text(encoding="utf-8"))
    assert all(r["audit_ok"] for r in report["records"])
    for r in report["records"]:
        assert set(r["checks"]) == {
            "tab_order", "id_plain_text", "checkbox_check",
            "persistence", "duplicate_names", "text_in_bounds",
        }
