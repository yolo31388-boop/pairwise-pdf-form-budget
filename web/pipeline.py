"""PDF 报名表填写与修复管线（对外接口）。

接口约定（见 README）：
- prepare(items=None)：可选的批量预处理，预热模板与字体缓存；可重复调用。
- process(batch, options=None)：处理一批业务记录，返回与 batch 等长的结果列表；
  单条记录的异常被捕获为 ``{"ok": False, "error": ...}``，不影响整批与长度约定。
- reset()：清理跨批缓存与计数，保证两次相同输入结果一致。

每条业务记录支持三种形态：

1. 嵌套任务：
   ``{"id": "R1", "template": "/path/form.pdf", "output": "/path/out.pdf",
      "fields": {"name": "张三", "id_card": "110101199003071234", ...}}``
2. 扁平字段（键可以是中文别名）：
   ``{"name": "张三", "身份证号": "110101199003071234",
      "报名类别": ["数学", "英语"], "性别": "男"}``
3. JobSpec（pdf_form.normalize_record 的产物）。

options 支持：``output_dir``（未给 output 时的落盘目录）、``return_bytes``
（结果里附带 pdf_bytes）。默认产物写入仓库 ``output/filled/``。

命令行：
    python3 -m web.pipeline --selftest     # 六项修复端到端自检，PASS 时退出码 0
    python3 web/pipeline.py --selftest     # 同上（直接以脚本方式运行）
"""

from __future__ import annotations

import argparse
import json
import sys
import traceback
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from web.pdf_form import (  # noqa: E402
    DEFAULT_OUTPUT_DIR,
    REPO_ROOT,
    audit_pdf,
    fill_form,
    normalize_record,
    run_selfcheck,
)

_STATE: dict[str, Any] = {
    "prepared": False,
    "prepare_items": 0,
    "processed": 0,
    "jobs": {},
}


def prepare(items: Any = None) -> dict[str, Any]:
    """批量预处理：登记条目数并预热（模板/字体均为惰性构建，这里只做状态就绪）。"""
    count = len(items) if items is not None else 0
    _STATE["prepared"] = True
    _STATE["prepare_items"] = count
    return {"prepared": True, "items": count}


def _resolve_output(spec, options: dict[str, Any], index: int) -> str | None:
    if spec.output:
        return spec.output
    output_dir = options.get("output_dir") or str(DEFAULT_OUTPUT_DIR)
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    safe_id = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(spec.record_id)) or f"REC-{index:04d}"
    return str(Path(output_dir) / f"{safe_id}.pdf")


def process_one(record: Any, options: dict[str, Any] | None = None, index: int = 0) -> dict[str, Any]:
    """处理单条记录，返回结构化结果。"""
    options = options or {}
    spec = normalize_record(record)
    output_path = _resolve_output(spec, options, index)

    template = spec.template or options.get("template")
    if template:
        source: Any = template
    else:
        # 默认使用内置的规范报名表模板（由版面定义确定性生成）
        from web.pdf_form import build_form_pdf

        source = build_form_pdf()

    report = fill_form(source, spec, output=output_path)
    audit = audit_pdf(output_path, spec)

    result: dict[str, Any] = {
        "ok": bool(report.get("ok") and audit["ok"]),
        "id": spec.record_id,
        "output_path": output_path,
        "fields_written": sorted(spec.text_values.keys()),
        "checkboxes": {k: v for k, v in spec.check_states.items() if v},
        "fixes": {k: v["ok"] for k, v in audit["checks"].items()},
        "audit_ok": audit["ok"],
        "audit_evidence": {k: v["evidence"] for k, v in audit["checks"].items()},
        "tab_order": audit["tab_order"],
    }
    if options.get("return_bytes"):
        result["pdf_bytes"] = report.get("pdf_bytes")
    _STATE["jobs"][spec.record_id] = result
    return result


def process(batch: Any, options: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """处理一批业务记录，返回与 batch 等长的结果列表（顺序一一对应）。"""
    if not batch:
        return []
    options = options or {}
    results: list[dict[str, Any]] = []
    for index, record in enumerate(batch):
        try:
            results.append(process_one(record, options, index))
        except Exception as exc:  # 脏记录/坏模板不拖垮整批
            results.append({
                "ok": False,
                "id": record.get("id") if isinstance(record, dict) else None,
                "error": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc(limit=4),
                "fixes": {},
            })
        _STATE["processed"] += 1
    return results


def reset() -> None:
    """清理跨批状态与缓存，保证后续批次不受之前调用影响。

    PDF 字体与模板都是无状态的确定性构建，没有需要清理的跨批缓存；
    这里只复位管线自己的批处理计数与作业记录。
    """
    _STATE.clear()
    _STATE.update({"prepared": False, "prepare_items": 0, "processed": 0, "jobs": {}})
    return None


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PDF 报名表修复管线")
    parser.add_argument("--selftest", action="store_true", help="运行六项修复端到端自检")
    parser.add_argument("--audit", type=str, default=None, help="对指定 PDF 跑六项审计并打印 JSON")
    parser.add_argument("--outdir", type=str, default=None, help="自检产物目录")
    args = parser.parse_args(argv)

    if args.audit:
        report = audit_pdf(args.audit)
        print(json.dumps(report, ensure_ascii=True, indent=2, default=str))
        return 0 if report["ok"] else 1

    # 默认动作即自检：保证 `python3 -m web.pipeline` 与平台最小调用都有可验证输出
    summary = run_selfcheck(args.outdir)
    compact = {
        "ok": summary["ok"],
        "buggy_tab_order": summary["buggy_tab_order"],
        "buggy_name_successor": summary["buggy_name_successor"],
        "records": [
            {"id": r["id"], "audit_ok": r["audit_ok"],
             "fixes": {k: v["ok"] for k, v in r["checks"].items()}}
            for r in summary["records"]
        ],
    }
    print("SELFTEST " + ("PASS" if summary["ok"] else "FAIL"))
    print(json.dumps(compact, ensure_ascii=True, indent=2))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(_main())
