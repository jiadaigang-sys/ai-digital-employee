"""补全包 3 终极验收脚本（发票直传多模态 OCR + 主管审批 REST 接口 + 升级版 Vue 3 工作台 + 四库探针）：
1. multipart 上传本地发票图片 -> 真实 Qwen3-VL-Plus OCR + 价税自洽 + 差标规则校验
2. 审批接口安全验收：普通员工越权审批 -> 403；主管查询待审批清单 -> 200
3. 升级版 Vue 3 网页工作台加载验收（含一键审批 & 发票传图组件）+ 四套底层存储 /api/v1/ready 全绿
"""

import asyncio
import sys
from pathlib import Path

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi.testclient import TestClient

from app.main import app
from scripts.verify_step14_15 import generate_mock_invoice_png

WANG = {"X-User-Id": "ou_wangjunjie_003"}
LI = {"X-User-Id": "ou_lihaotian_002"}


def main() -> None:
    img_path = Path("data/mock_hotel_invoice.png")
    if not img_path.exists():
        generate_mock_invoice_png(img_path)

    with TestClient(app) as client:
        print("=== [1/3] 发票图片直传 -> Qwen3-VL-Plus 真实 OCR + 差标预审 ===")
        with img_path.open("rb") as f:
            r_ocr = client.post(
                "/api/v1/expense/invoice/upload-ocr",
                headers=WANG,
                files={"file": ("mock_hotel_invoice.png", f, "image/png")},
            )
        assert r_ocr.status_code == 200, r_ocr.text
        d = r_ocr.json()["data"]
        assert d["ocr"]["total_amount"] == 1196.0, d["ocr"]
        assert d["ocr"]["math_check_passed"] is True, d["ocr"]
        print(
            f"[OK] 多模态 OCR 识别成功: 金额=¥{d['ocr']['total_amount']} | "
            f"价税自洽={d['ocr']['math_check_passed']} | "
            f"关联行程={d['trip']['destination']} | "
            f"自动派生餐补=¥{d['rule_check']['meal_allowance']}"
        )

        print("\n=== [2/3] 审批中心 REST 接口与防越权校验 ===")
        # 普通员工王俊杰企图审批 -> 403 拦截
        r_deny = client.post(
            "/api/v1/approvals/action",
            headers=WANG,
            json={"business_type": "leave", "business_id": 1, "action": "approve"},
        )
        assert r_deny.status_code == 403, f"普通员工竟未被拦住: {r_deny.text}"
        print(f"[OK] 普通员工越权审批被 403 拦死: {r_deny.json()['detail']}")

        # 主管李昊天查询待办清单 -> 200
        r_list = client.get("/api/v1/approvals/pending", headers=LI)
        assert r_list.status_code == 200, r_list.text
        pending = r_list.json()["data"]
        print(f"[OK] 主管李昊天待审批清单查询成功，当前共 {len(pending)} 条待办")

        print("\n=== [3/3] Vue 3 工作台页面 + 四套底层存储 /api/v1/ready 终极巡检 ===")
        r_html = client.get("/")
        assert r_html.status_code == 200
        assert "handleApproval" in r_html.text and "onUploadInvoice" in r_html.text
        print("[OK] Vue 3 升级版工作台已就绪（含主管一键审批卡片 + 发票传图 OCR 按钮）")

        r_ready = client.get("/api/v1/ready")
        assert r_ready.status_code == 200, r_ready.text
        deps = r_ready.json()["dependencies"]
        for name, st in deps.items():
            assert st["ok"] is True, f"{name} 未就绪: {st}"
        print(f"[OK] 四套底层存储全绿在线: {list(deps.keys())}")

    print("\n============================================================")
    print("🏆 补全包 3 全部通过！AI 数字员工平台 8 大核心模块 100% 完美收官！")
    print("============================================================")


if __name__ == "__main__":
    main()