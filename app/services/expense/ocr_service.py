"""第 14 步 · 基于阿里云百炼 Qwen-VL-Max 的多模态发票 OCR 识别引擎（对应文档 07f01 & 08g）。

核心防线：
1. asyncio.Semaphore(3) 并发限流，防批量上传打爆百炼 QPS；
2. 0.85 置信度门禁：低置信度字段自动打标 needs_confirm=True；
3. 价税自洽校验：验证 不含税金额 + 税额 ≈ 价税合计（容差 0.05 元）；
4. Redis 10 分钟暂存（dep:tmp:ocr:{request_id}），避免重复消耗多模态 API。
"""

import asyncio
import base64
import json
import logging
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

import httpx

from app.config.settings import settings
from app.core.redis_client import get_redis, make_key

logger = logging.getLogger(__name__)

CONFIDENCE_THRESHOLD = 0.85
OCR_CACHE_TTL_SECONDS = 600  # 10 分钟（对应文档 05e）

INVOICE_OCR_PROMPT = """你是一名严谨的企业财务票据识别专家。请仔细识别图片中的发票，严格只返回一段标准 JSON（不要输出其他解释文字）：
{
  "invoice_type": "发票类型（增值税普通发票/增值税专用发票/电子发票/出租车票/火车票/机票行程单/其他）",
  "invoice_code": "发票代码",
  "invoice_number": "发票号码",
  "invoice_date": "开票日期（YYYY-MM-DD）",
  "total_amount": 1196.00,
  "amount_without_tax": 1128.30,
  "tax_amount": 67.70,
  "buyer_name": "购买方公司名称",
  "buyer_tax_id": "购买方纳税人识别号",
  "seller_name": "销售方名称",
  "items_description": "货物或应税劳务名称摘要",
  "confidence": {
    "invoice_type": 0.96,
    "invoice_code": 0.95,
    "invoice_number": 0.95,
    "invoice_date": 0.95,
    "total_amount": 0.98,
    "buyer_name": 0.95
  }
}
规则：无法辨认的字段填 null 且对应 confidence 填 0.0，绝不允许编造数字。"""


@dataclass
class InvoiceOCRResult:
    """发票结构化识别强契约结果。"""

    invoice_type: Optional[str] = None
    invoice_code: Optional[str] = None
    invoice_number: Optional[str] = None
    invoice_date: Optional[str] = None
    total_amount: Optional[float] = None
    amount_without_tax: Optional[float] = None
    tax_amount: Optional[float] = None
    buyer_name: Optional[str] = None
    buyer_tax_id: Optional[str] = None
    seller_name: Optional[str] = None
    items_description: Optional[str] = None
    confidence: dict[str, float] = field(default_factory=dict)
    math_check_passed: bool = True
    needs_confirm: bool = False
    low_confidence_fields: list[str] = field(default_factory=list)


class QwenVLOCRService:
    """阿里云百炼 Qwen-VL-Max 多模态发票识别调度器。"""

    def __init__(self) -> None:
        if not settings.DASHSCOPE_API_KEY:
            raise RuntimeError("缺少 DASHSCOPE_API_KEY")
        self.api_key = settings.DASHSCOPE_API_KEY
        self.model = settings.LLM_MODEL_VL  # 默认 qwen-vl-max
        self.url = f"{settings.DASHSCOPE_BASE_URL.rstrip('/')}/chat/completions"
        self._semaphore = asyncio.Semaphore(3)  # 最多 3 路并发保护 QPS

    @staticmethod
    def _to_image_url(image_source: str) -> str:
        """支持公网 URL、data URI 或本地图片路径（自动转 base64 data URI）。"""
        if image_source.startswith(("http://", "https://", "data:")):
            return image_source
        p = Path(image_source)
        suffix = p.suffix.lower().lstrip(".") or "png"
        mime = "jpeg" if suffix in {"jpg", "jpeg"} else suffix
        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
        return f"data:image/{mime};base64,{b64}"

    async def recognize_invoice(
        self, image_source: str, request_id: str
    ) -> InvoiceOCRResult:
        """识别单张发票：查 Redis 缓存 -> 信号量限流调用 Qwen-VL -> 置信度+价税校验 -> 回填缓存。"""
        cache_key = make_key("tmp", "ocr", request_id)
        redis = get_redis()
        if redis is not None:
            try:
                cached = await redis.get(cache_key)
                if cached:
                    logger.info("命中发票 OCR 缓存: %s", request_id)
                    return InvoiceOCRResult(**json.loads(cached))
            except Exception:
                pass

        image_url = self._to_image_url(image_source)
        async with self._semaphore:
            raw_text = await self._call_qwen_vl(image_url)

        result = self._parse_json_safely(raw_text)
        self._apply_financial_gates(result)

        if redis is not None:
            try:
                await redis.set(
                    cache_key,
                    json.dumps(asdict(result), ensure_ascii=False),
                    ex=OCR_CACHE_TTL_SECONDS,
                )
            except Exception as exc:
                logger.warning("写入 OCR Redis 缓存失败: %s", exc)
        return result

    async def _call_qwen_vl(self, image_url: str) -> str:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "temperature": 0.0,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": image_url}},
                        {"type": "text", "text": INVOICE_OCR_PROMPT},
                    ],
                }
            ],
        }
        async with httpx.AsyncClient(timeout=45.0) as client:
            resp = await client.post(self.url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
            return data["choices"][0]["message"]["content"]

    @staticmethod
    def _safe_float(val: Any) -> Optional[float]:
        if val is None or val == "":
            return None
        try:
            return float(str(val).replace("¥", "").replace("￥", "").replace(",", "").strip())
        except (ValueError, TypeError):
            return None

    def _parse_json_safely(self, raw_text: str) -> InvoiceOCRResult:
        """正则容错解析器：兼容模型偶发包裹 ```json ... ``` 的情况。"""
        parsed: dict[str, Any] | None = None
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            m = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw_text)
            if m:
                parsed = json.loads(m.group(1))
            else:
                m2 = re.search(r"\{[\s\S]*\}", raw_text)
                if m2:
                    parsed = json.loads(m2.group(0))

        if not isinstance(parsed, dict):
            logger.warning("OCR 输出非 JSON，强制降级人工核验: %s", raw_text[:150])
            return InvoiceOCRResult(needs_confirm=True, math_check_passed=False)

        return InvoiceOCRResult(
            invoice_type=parsed.get("invoice_type"),
            invoice_code=str(parsed["invoice_code"]) if parsed.get("invoice_code") else None,
            invoice_number=str(parsed["invoice_number"]) if parsed.get("invoice_number") else None,
            invoice_date=parsed.get("invoice_date"),
            total_amount=self._safe_float(parsed.get("total_amount")),
            amount_without_tax=self._safe_float(parsed.get("amount_without_tax")),
            tax_amount=self._safe_float(parsed.get("tax_amount")),
            buyer_name=parsed.get("buyer_name"),
            buyer_tax_id=parsed.get("buyer_tax_id"),
            seller_name=parsed.get("seller_name"),
            items_description=parsed.get("items_description"),
            confidence=parsed.get("confidence") or {},
        )

    def _apply_financial_gates(self, result: InvoiceOCRResult) -> None:
        """执行双财务门禁：0.85 置信度门禁 + 价税合计算术自洽校验。"""
        low_fields = [
            k
            for k, score in result.confidence.items()
            if isinstance(score, (int, float)) and score < CONFIDENCE_THRESHOLD
        ]

        # 价税自洽校验：不含税金额 + 税额 ≈ 价税合计（容差 0.05 元）
        if (
            result.total_amount is not None
            and result.amount_without_tax is not None
            and result.tax_amount is not None
        ):
            diff = abs((result.amount_without_tax + result.tax_amount) - result.total_amount)
            if diff > 0.05:
                result.math_check_passed = False
                if "total_amount" not in low_fields:
                    low_fields.append("total_amount")

        result.low_confidence_fields = low_fields
        result.needs_confirm = (
            bool(low_fields) or not result.math_check_passed or result.total_amount is None
        )