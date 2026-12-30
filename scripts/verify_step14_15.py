"""第 14~15 步全项验收脚本（Qwen-VL 真实发票识图 + 可配置规则引擎 + 防重拦截）：
1. 用 PyMuPDF 生成一张中文模拟酒店增值税普通发票 PNG（上海全季酒店 2 晚 1196.00 元）
2. 真实发给阿里云百炼 qwen-vl-max 做零模板多模态 OCR，验证金额识别 + 价税自洽校验 + Redis 缓存
3. 规则引擎 3 连验：
   - 合规：上海 2 晚 1196 元（均价 598 <= 600）-> 通过 + 自动派生 3 天免票餐补 600 元
   - 超标：上海 2 晚 1400 元（均价 700 > 600）-> 精准拦截并指出每晚超标 100 元
   - 重复发票：复用 MySQL t_invoice 里已报销的 ('3101', 'INV20250310002') -> 100% 拦截
"""

import asyncio
import sys
import uuid
from datetime import date
from pathlib import Path

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

import pymupdf

from app.core.database import close_mysql, init_mysql
from app.core.redis_client import close_redis, init_redis
from app.services.expense.ocr_service import QwenVLOCRService
from app.services.expense.rule_engine import ExpenseRuleEngine


def generate_mock_invoice_png(output_path: Path) -> Path:
    """现场绘制一张清晰的模拟中文增值税普通发票 PNG，供 Qwen-VL 真实识图。"""
    doc = pymupdf.open()
    page = doc.new_page(width=760, height=440)
    font_path = r"C:\Windows\Fonts\simhei.ttf"
    page.insert_font(fontname="zh", fontfile=font_path)

    # 边框
    page.draw_rect(pymupdf.Rect(20, 20, 740, 420), color=(0.75, 0.2, 0.2), width=2)
    lines = [
        (230, 62, 22, "上海增值税电子普通发票"),
        (45, 105, 14, "发票代码：031002600111          发票号码：202608139999"),
        (45, 135, 14, "开票日期：2026-08-13"),
        (45, 175, 14, "购买方名称：星云科技有限公司"),
        (45, 205, 14, "购买方纳税人识别号：91320100MA2X888888"),
        (45, 250, 14, "货物或应税劳务名称：*住宿服务* 住宿费（2晚）"),
        (45, 285, 14, "不含税金额：1128.30 元       税额（6%）：67.70 元"),
        (45, 325, 16, "价税合计（小写）：￥1196.00 元"),
        (45, 375, 14, "销售方名称：上海全季酒店管理有限公司"),
    ]
    for x, y, size, content in lines:
        page.insert_text((x, y), content, fontsize=size, fontname="zh", color=(0.1, 0.1, 0.1))

    pix = page.get_pixmap(dpi=150)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    pix.save(str(output_path))
    doc.close()
    return output_path


async def main() -> None:
    await init_mysql()
    await init_redis()
    try:
        print("=== [1/4] 生成模拟酒店发票 PNG 并调用阿里云百炼 Qwen-VL-Max 真实识图 ===")
        img_path = generate_mock_invoice_png(Path("data/mock_hotel_invoice.png"))
        ocr_svc = QwenVLOCRService()
        req_id = f"REQ_{uuid.uuid4().hex[:8]}"
        ocr_res = await ocr_svc.recognize_invoice(str(img_path), request_id=req_id)
        print(f"发票类型: {ocr_res.invoice_type}")
        print(f"代码/号码: {ocr_res.invoice_code} / {ocr_res.invoice_number}")
        print(f"抬头/日期: {ocr_res.buyer_name} | {ocr_res.invoice_date}")
        print(
            f"价税合计: {ocr_res.total_amount} (不含税 {ocr_res.amount_without_tax} + 税额 {ocr_res.tax_amount})"
        )
        print(f"价税自洽={ocr_res.math_check_passed} | 需人工确认={ocr_res.needs_confirm}")
        assert ocr_res.total_amount == 1196.0, f"金额识别偏差: {ocr_res.total_amount}"
        assert ocr_res.math_check_passed is True, "价税自洽校验未通过"

        engine = ExpenseRuleEngine()
        trip_start = date(2026, 8, 11)
        trip_end = date(2026, 8, 13)

        print("\n=== [2/4] 规则校验场景 A：合规住宿（上海 2 晚 1196 元 = 598/晚 <= 600）===")
        rep_ok = await engine.check_invoice_against_trip(
            ocr_data={
                "invoice_code": ocr_res.invoice_code,
                "invoice_number": ocr_res.invoice_number,
                "invoice_date": ocr_res.invoice_date,
                "total_amount": ocr_res.total_amount,
                "buyer_name": ocr_res.buyer_name,
                "seller_name": ocr_res.seller_name,
                "items_description": ocr_res.items_description,
            },
            destination="上海",
            trip_start=trip_start,
            trip_end=trip_end,
            nights=2,
            days=3,
        )
        print(
            f"passed={rep_ok.passed} | 分类={rep_ok.category} | 票面={rep_ok.invoice_amount} "
            f"| 自动派生3天免票餐补={rep_ok.meal_allowance} | 报销总计={rep_ok.total_reimbursable}"
        )
        assert rep_ok.passed is True
        assert rep_ok.meal_allowance == 600.0
        assert rep_ok.total_reimbursable == 1796.0

        print("\n=== [3/4] 规则校验场景 B：超标住宿拦截（上海 2 晚 1400 元 = 700/晚 > 600）===")
        rep_over = await engine.check_invoice_against_trip(
            ocr_data={
                "invoice_code": "031002600112",
                "invoice_number": "202608138888",
                "invoice_date": "2026-08-13",
                "total_amount": 1400.0,
                "buyer_name": "星云科技有限公司",
                "items_description": "住宿费",
            },
            destination="上海",
            trip_start=trip_start,
            trip_end=trip_end,
            nights=2,
            days=3,
        )
        print(f"passed={rep_over.passed} | 拦截原因={[v.message for v in rep_over.violations]}")
        assert rep_over.passed is False
        assert any("超标 100.00 元" in v.message for v in rep_over.violations)

        print("\n=== [4/4] 规则校验场景 C：全局发票防重拦截（拿历史已报销发票再交一次）===")
        rep_dup = await engine.check_invoice_against_trip(
            ocr_data={
                "invoice_code": "3101",
                "invoice_number": "INV20250310002",  # MySQL t_invoice 中已存在的历史发票
                "invoice_date": "2026-08-13",
                "total_amount": 1196.0,
                "buyer_name": "星云科技有限公司",
                "items_description": "住宿费",
            },
            destination="上海",
            trip_start=trip_start,
            trip_end=trip_end,
            nights=2,
            days=3,
        )
        print(f"passed={rep_dup.passed} | 拦截原因={[v.message for v in rep_dup.violations]}")
        assert rep_dup.passed is False
        assert any("严禁重复提交" in v.message for v in rep_dup.violations)

        print("\n==========================================")
        print("🎉 第 4 关（Qwen-VL 发票 OCR + 可配置规则引擎）全部验收通过！")
        print("==========================================")
    finally:
        await close_redis()
        await close_mysql()


if __name__ == "__main__":
    asyncio.run(main())