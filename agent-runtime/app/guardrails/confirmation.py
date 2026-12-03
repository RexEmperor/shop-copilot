"""高危写操作（如 create_aftersale 发起退款、create_order 创建订单）通用 Harness 策略、强制二次确认与幂等防重。"""
from dataclasses import dataclass
import hashlib
import json
import logging
import re
import time
from typing import Any, Awaitable, Callable
import uuid

logger = logging.getLogger("guardrails.confirmation")

# 需要强制二次确认的资金/交易高危写工具集合
HIGH_RISK_WRITE_TOOLS = frozenset({"create_aftersale", "create_order"})

_CONFIRM_RE = re.compile(
    r"^(确认|确定|确认提交|确定提交|确认下单|确定下单|确认购买|确定购买|"
    r"是的[，,\s]*确认|好的[，,\s]*确认|好的[，,\s]*下单|同意提交|确认申请|confirm|yes)$",
    re.IGNORECASE,
)
_CANCEL_RE = re.compile(
    r"^(取消|撤销|算了|不退了|不申请了|不买了|不下单了|不用了|取消提交|取消下单|cancel|no)$",
    re.IGNORECASE,
)

_AFTERSALE_TYPE_LABELS = {
    0: "仅退款",
    1: "退货退款",
}

_PHONE_RE = re.compile(r"^[0-9+\-\s]{7,32}$")
_PLACEHOLDER_NAMES = frozenset({
    "张三", "李四", "王五", "测试", "测试用户", "用户", "匿名", "未知", "待填写", "无",
    "none", "null", "test", "user", "default",
})
_PLACEHOLDER_PHONES = frozenset({
    "13800138000", "13800000000", "13900000000", "12345678901", "11111111111", "00000000000",
})
_PLACEHOLDER_ADDR_KEYWORDS = ("待填写", "请填写", "未知", "默认地址", "测试地址", "xxx", "示例占位")


@dataclass(frozen=True)
class PreparedHighRiskAction:
    ok: bool
    normalized_args: dict[str, Any]
    summary: dict[str, Any] | None = None
    prompt_message: str = ""
    rejection_payload: dict[str, Any] | None = None


def compute_idempotency_key(session_id: str, tool_name: str, args: dict[str, Any]) -> str:
    canonical = json.dumps(
        {"session_id": session_id, "tool": tool_name, "args": args},
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def classify_confirmation_reply(user_message: str) -> str | None:
    """识别用户是否明确回复“确认/确认下单/确认提交”或“取消”；非明确表态返回 None。"""
    text = (user_message or "").strip().strip("！!。.，, ")
    if _CONFIRM_RE.match(text):
        return "confirm"
    if _CANCEL_RE.match(text):
        return "cancel"
    return None


def _cents_to_yuan(cents: int) -> str:
    return f"{cents / 100:.2f}"


def format_action_summary(
    tool_name: str,
    args: dict[str, Any],
    *,
    enriched: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """为高危写工具生成统一的前后端摘要结构（同时兼容既有售后字段）。"""
    extra = enriched or {}
    if tool_name == "create_aftersale":
        raw_type = args.get("type", 0)
        try:
            type_code = int(raw_type)
        except (TypeError, ValueError):
            type_code = 0
        order_no = str(args.get("orderNo") or "未知订单号")
        aftersale_type = _AFTERSALE_TYPE_LABELS.get(type_code, str(raw_type))
        reason = str(args.get("reason") or "未填写原因")
        return {
            "tool": tool_name,
            "actionLabel": "售后申请",
            "title": "🔐 请核对售后申请信息",
            "confirmLabel": "确认提交",
            "confirmCommand": "确认提交",
            "orderNo": order_no,
            "aftersaleType": aftersale_type,
            "typeCode": type_code,
            "reason": reason,
            "fields": [
                {"label": "订单号", "value": order_no},
                {"label": "售后类型", "value": aftersale_type},
                {"label": "申请原因", "value": reason},
            ],
        }

    if tool_name == "create_order":
        product_id = args.get("productId")
        quantity = args.get("quantity", 1)
        receiver_name = str(args.get("receiverName") or "未填写")
        receiver_phone = str(args.get("receiverPhone") or "未填写")
        shipping_address = str(args.get("shippingAddress") or "未填写")
        product_name = str(extra.get("productName") or f"商品 #{product_id}")
        unit_price_yuan = extra.get("unitPriceYuan")
        total_amount_yuan = extra.get("totalAmountYuan")
        stock = extra.get("stock")

        fields = [
            {"label": "商品名称", "value": f"{product_name}（ID: {product_id}）"},
            {
                "label": "单价 × 数量",
                "value": f"¥{unit_price_yuan} × {quantity}" if unit_price_yuan else f"{quantity} 件",
            },
        ]
        if total_amount_yuan:
            fields.append({"label": "应付总额", "value": f"¥{total_amount_yuan}"})
        fields.extend([
            {"label": "收货人", "value": f"{receiver_name}（{receiver_phone}）"},
            {"label": "收货地址", "value": shipping_address},
        ])
        summary: dict[str, Any] = {
            "tool": tool_name,
            "actionLabel": "商品下单",
            "title": "🛒 请核对下单信息",
            "confirmLabel": "确认下单",
            "confirmCommand": "确认下单",
            "productId": product_id,
            "productName": product_name,
            "quantity": quantity,
            "unitPriceYuan": unit_price_yuan,
            "totalAmountYuan": total_amount_yuan,
            "stock": stock,
            "receiverName": receiver_name,
            "receiverPhone": receiver_phone,
            "shippingAddress": shipping_address,
            "fields": fields,
        }
        return summary

    return {
        "tool": tool_name,
        "actionLabel": "敏感操作",
        "title": "🔐 请核对操作信息",
        "confirmLabel": "确认提交",
        "confirmCommand": "确认提交",
        "args": dict(args),
        "fields": [{"label": str(k), "value": str(v)} for k, v in args.items()],
    }


def _is_placeholder_receiver(name: str, phone: str, address: str) -> list[str]:
    problems: list[str] = []
    norm_name = name.strip()
    if not norm_name or len(norm_name) > 64 or norm_name.lower() in _PLACEHOLDER_NAMES:
        problems.append("收货人姓名（请提供真实姓名，禁止使用占位符）")

    norm_phone = phone.strip()
    digits_only = re.sub(r"\D", "", norm_phone)
    if (
        not norm_phone
        or not _PHONE_RE.match(norm_phone)
        or digits_only in _PLACEHOLDER_PHONES
        or len(digits_only) < 7
    ):
        problems.append("收货人手机号（请提供有效联系方式，禁止使用占位符）")

    norm_addr = address.strip()
    lower_addr = norm_addr.lower()
    if (
        len(norm_addr) < 5
        or len(norm_addr) > 255
        or any(kw in lower_addr for kw in _PLACEHOLDER_ADDR_KEYWORDS)
    ):
        problems.append("详细收货地址（请提供完整收货地址，禁止使用占位符）")
    return problems


async def prepare_high_risk_tool_call(
    tool_name: str,
    args: dict[str, Any],
    *,
    execute_fn: Callable[[str, dict[str, Any], dict[str, Any]], Awaitable[str]],
    context: dict[str, Any],
) -> PreparedHighRiskAction:
    """高危写工具进入二次确认前的代码级校验与实时回源核验。"""
    raw_args = dict(args or {})

    if tool_name == "create_aftersale":
        summary = format_action_summary(tool_name, raw_args)
        return PreparedHighRiskAction(
            ok=True,
            normalized_args=raw_args,
            summary=summary,
            prompt_message=(
                "【资金操作二次确认拦截】系统已暂停直接提交售后申请。"
                "请向用户清晰核对以上订单号、售后类型与原因，并明确请用户回复"
                "“确认提交”完成申请，或回复“取消”放弃操作。"
            ),
        )

    if tool_name == "create_order":
        try:
            product_id = int(raw_args.get("productId"))
        except (TypeError, ValueError):
            product_id = 0
        try:
            quantity = int(raw_args.get("quantity", 1))
        except (TypeError, ValueError):
            quantity = 0

        if product_id <= 0:
            return PreparedHighRiskAction(
                ok=False,
                normalized_args=raw_args,
                rejection_payload={
                    "success": False,
                    "code": 400,
                    "message": "缺少合法的商品 ID，请先通过 search_products 或 get_product_detail 确认商品后再下单。",
                },
            )
        if quantity < 1 or quantity > 99:
            return PreparedHighRiskAction(
                ok=False,
                normalized_args=raw_args,
                rejection_payload={
                    "success": False,
                    "code": 400,
                    "message": "购买数量必须为 1 到 99 之间的整数，请向用户确认购买数量。",
                },
            )

        receiver_name = str(raw_args.get("receiverName") or "").strip()
        receiver_phone = str(raw_args.get("receiverPhone") or "").strip()
        shipping_address = str(raw_args.get("shippingAddress") or "").strip()
        missing = _is_placeholder_receiver(receiver_name, receiver_phone, shipping_address)
        if missing:
            return PreparedHighRiskAction(
                ok=False,
                normalized_args=raw_args,
                rejection_payload={
                    "success": False,
                    "code": 400,
                    "missing_fields": missing,
                    "message": (
                        "【下单前置校验拦截】收货信息不完整或疑似占位符，禁止编造："
                        + "、".join(missing)
                        + "。请先向用户确认真实收货人姓名、手机号与详细收货地址（可先查 list_orders 询问是否沿用历史订单地址）。"
                    ),
                },
            )

        # 强制实时回源校验商品在售状态、最新单价与可用库存
        try:
            detail_raw = await execute_fn(
                "get_product_detail", {"productId": product_id}, context
            )
        except Exception as exc:
            return PreparedHighRiskAction(
                ok=False,
                normalized_args=raw_args,
                rejection_payload={
                    "success": False,
                    "code": 503,
                    "message": f"下单前核验商品实时价格与库存失败：{exc!r}",
                },
            )

        try:
            detail_payload = json.loads(detail_raw)
        except json.JSONDecodeError:
            return PreparedHighRiskAction(
                ok=False,
                normalized_args=raw_args,
                rejection_payload={
                    "success": False,
                    "code": 502,
                    "message": f"核验商品详情返回异常：{detail_raw[:160]}",
                },
            )

        if not isinstance(detail_payload, dict) or not detail_payload.get("success"):
            code = int(detail_payload.get("code", 404)) if isinstance(detail_payload, dict) else 404
            msg = (
                str(detail_payload.get("message") or "商品不存在或已下架")
                if isinstance(detail_payload, dict)
                else "商品不存在或已下架"
            )
            return PreparedHighRiskAction(
                ok=False,
                normalized_args=raw_args,
                rejection_payload={"success": False, "code": code, "message": msg},
            )

        pdata = detail_payload.get("data") or {}
        if pdata.get("status") is not None and int(pdata.get("status")) != 1:
            return PreparedHighRiskAction(
                ok=False,
                normalized_args=raw_args,
                rejection_payload={"success": False, "code": 409, "message": "该商品已下架，暂不支持下单。"},
            )
        stock = pdata.get("stock")
        if stock is not None and int(stock) < quantity:
            return PreparedHighRiskAction(
                ok=False,
                normalized_args=raw_args,
                rejection_payload={
                    "success": False,
                    "code": 409,
                    "message": f"商品库存不足（当前仅剩 {int(stock)} 件，您选择了 {quantity} 件），请调整数量或挑选其他商品。",
                },
            )

        price_cents = pdata.get("priceCents")
        unit_price_yuan = pdata.get("priceYuan")
        if price_cents is not None:
            price_cents_int = int(price_cents)
            unit_price_yuan = unit_price_yuan or _cents_to_yuan(price_cents_int)
            total_amount_yuan = _cents_to_yuan(price_cents_int * quantity)
        elif unit_price_yuan is not None:
            try:
                total_amount_yuan = f"{float(unit_price_yuan) * quantity:.2f}"
            except ValueError:
                total_amount_yuan = None
        else:
            total_amount_yuan = None

        normalized_args = {
            "productId": product_id,
            "quantity": quantity,
            "receiverName": receiver_name,
            "receiverPhone": receiver_phone,
            "shippingAddress": shipping_address,
        }
        summary = format_action_summary(
            tool_name,
            normalized_args,
            enriched={
                "productName": pdata.get("name") or f"商品 #{product_id}",
                "unitPriceYuan": unit_price_yuan,
                "totalAmountYuan": total_amount_yuan,
                "stock": stock,
            },
        )
        return PreparedHighRiskAction(
            ok=True,
            normalized_args=normalized_args,
            summary=summary,
            prompt_message=(
                "【交易操作二次确认拦截】系统已实时核验商品价格与库存，并暂停直接建单。"
                "请向用户清晰展示商品名称、单价、数量、应付总额及收货人/手机号/收货地址，"
                "并明确请用户点击“确认下单”（或回复“确认下单”）完成下单，或回复“取消”放弃操作。"
            ),
        )

    summary = format_action_summary(tool_name, raw_args)
    return PreparedHighRiskAction(
        ok=True,
        normalized_args=raw_args,
        summary=summary,
        prompt_message="【高危操作二次确认拦截】系统已暂停直接执行，请引导用户核对后回复“确认提交”或“取消”。",
    )


def format_cancel_reply(tool_name: str, summary: dict[str, Any]) -> str:
    if tool_name == "create_aftersale":
        return f"好的，已取消订单 {summary.get('orderNo', '')} 的售后提交，未产生任何操作。"
    if tool_name == "create_order":
        product_name = summary.get("productName") or f"商品 #{summary.get('productId', '')}"
        return f"好的，已取消【{product_name}】的下单操作，未创建订单也未扣减库存。"
    return "好的，已取消本次操作，未产生任何写入。"


def format_duplicate_reply(tool_name: str, summary: dict[str, Any]) -> str:
    if tool_name == "create_aftersale":
        return "该笔售后申请已提交过（系统已做幂等防重拦截，未重复提交），您可直接查询售后进度。"
    if tool_name == "create_order":
        return "该笔订单已提交过（系统已做幂等防重拦截，未重复下单与扣减库存），您可直接查询订单列表核对进度。"
    return "该操作已执行过（系统已做幂等防重拦截，未重复提交）。"


def format_exception_reply(tool_name: str, summary: dict[str, Any], exc: Exception) -> str:
    if tool_name == "create_aftersale":
        return (
            f"提交订单 {summary.get('orderNo', '')} 的售后申请时服务暂时异常（{exc}），"
            "已自动释放提交锁，请稍后重试或回复“转人工”处理。"
        )
    if tool_name == "create_order":
        product_name = summary.get("productName") or f"商品 #{summary.get('productId', '')}"
        return (
            f"创建【{product_name}】订单时服务暂时异常（{exc}），"
            "已自动释放提交锁，请稍后重试或回复“转人工”处理。"
        )
    return f"执行操作时服务暂时异常（{exc}），已自动释放提交锁，请稍后重试。"


def format_confirmed_tool_reply(tool_name: str, summary: dict[str, Any], raw_output: str) -> str:
    try:
        parsed = json.loads(raw_output)
    except json.JSONDecodeError:
        return f"已按您的确认提交操作，系统返回：{raw_output}"

    if isinstance(parsed, dict) and parsed.get("success"):
        data = parsed.get("data") or {}
        if tool_name == "create_aftersale":
            ticket_no = data.get("ticketNo") or "已生成"
            refund_yuan = data.get("refundYuan") or "按订单实付金额核定"
            return (
                f"已为您成功提交售后申请！\n"
                f"- 售后工单号：**{ticket_no}**\n"
                f"- 关联订单号：{summary.get('orderNo')}\n"
                f"- 售后类型：{summary.get('aftersaleType')}\n"
                f"- 退款金额：{refund_yuan} 元\n"
                f"- 当前状态：待审核（商家承诺 48 小时内审核处理）"
            )
        if tool_name == "create_order":
            order_no = data.get("orderNo") or "已生成"
            product_name = data.get("productNameSnapshot") or summary.get("productName") or "商品"
            quantity = data.get("quantity") or summary.get("quantity") or 1
            total_yuan = data.get("totalAmountYuan") or summary.get("totalAmountYuan") or "以订单为准"
            status_text = data.get("statusText") or "待支付"
            receiver_name = data.get("receiverName") or summary.get("receiverName") or ""
            receiver_phone = data.get("receiverPhone") or summary.get("receiverPhone") or ""
            shipping_address = data.get("shippingAddress") or summary.get("shippingAddress") or ""
            return (
                f"已为您成功创建订单！\n"
                f"- 订单号：**{order_no}**\n"
                f"- 商品：{product_name} × {quantity}\n"
                f"- 应付总额：**{total_yuan} 元**\n"
                f"- 收货信息：{receiver_name}（{receiver_phone}），{shipping_address}\n"
                f"- 当前状态：{status_text}（库存已为您锁定，请及时完成支付）"
            )
        return f"操作已确认并执行成功：{json.dumps(data, ensure_ascii=False)}"

    err_msg = parsed.get("message") if isinstance(parsed, dict) else raw_output
    if tool_name == "create_aftersale":
        return (
            f"抱歉，按您的确认提交订单 {summary.get('orderNo', '')} 的售后申请时被业务规则拦截：{err_msg}。"
            "如仍有疑问，可回复“转人工”由人工客服协助核实。"
        )
    if tool_name == "create_order":
        product_name = summary.get("productName") or f"商品 #{summary.get('productId', '')}"
        return (
            f"抱歉，按您的确认创建【{product_name}】订单时被业务规则拦截：{err_msg}。"
            "您可重新调整商品或数量，或回复“转人工”由人工客服协助处理。"
        )
    return f"抱歉，执行确认操作时被业务规则拦截：{err_msg}。"


class ConfirmationManager:
    """管理会话级待确认资金/交易操作与幂等去重记录（优先 Redis，Redis 不可用时自动降级进程内存）。"""

    def __init__(
        self,
        *,
        redis_client=None,
        pending_ttl_s: int = 300,
        idempotency_ttl_s: int = 600,
    ):
        self._redis = redis_client
        self.pending_ttl_s = pending_ttl_s
        self.idempotency_ttl_s = idempotency_ttl_s
        self._mem_pending: dict[str, tuple[float, dict[str, Any]]] = {}
        self._mem_executed: dict[str, tuple[float, str]] = {}

    def _pending_key(self, session_id: str) -> str:
        return f"guard:pending:{session_id}"

    def _idem_key(self, idempotency_key: str) -> str:
        return f"guard:idem:{idempotency_key}"

    async def create_pending(
        self,
        session_id: str,
        tool_name: str,
        args: dict[str, Any],
        *,
        summary: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        confirm_id = uuid.uuid4().hex[:8]
        idem_key = compute_idempotency_key(session_id, tool_name, args)
        record = {
            "confirm_id": confirm_id,
            "idempotency_key": idem_key,
            "tool": tool_name,
            "args": dict(args),
            "summary": summary if summary is not None else format_action_summary(tool_name, args),
            "created_at": time.time(),
        }
        payload = json.dumps(record, ensure_ascii=False)
        if self._redis is not None:
            try:
                await self._redis.set(self._pending_key(session_id), payload, ex=self.pending_ttl_s)
                return record
            except Exception as exc:
                logger.warning("Redis set pending failed, fallback to memory: %r", exc)
        self._mem_pending[session_id] = (time.monotonic() + self.pending_ttl_s, record)
        return record

    async def get_pending(self, session_id: str) -> dict[str, Any] | None:
        if self._redis is not None:
            try:
                raw = await self._redis.get(self._pending_key(session_id))
                if raw:
                    return json.loads(raw)
            except Exception as exc:
                logger.warning("Redis get pending failed, fallback to memory: %r", exc)
        item = self._mem_pending.get(session_id)
        if not item:
            return None
        expires_at, record = item
        if time.monotonic() > expires_at:
            self._mem_pending.pop(session_id, None)
            return None
        return dict(record)

    async def clear_pending(self, session_id: str) -> None:
        self._mem_pending.pop(session_id, None)
        if self._redis is not None:
            try:
                await self._redis.delete(self._pending_key(session_id))
            except Exception as exc:
                logger.warning("Redis delete pending failed: %r", exc)

    async def acquire_idempotency(self, idempotency_key: str) -> bool:
        """原子占位幂等键：首次返回 True（允许执行），重复提交返回 False（防重拦截）。"""
        if self._redis is not None:
            try:
                acquired = await self._redis.set(
                    self._idem_key(idempotency_key),
                    "EXECUTING",
                    nx=True,
                    ex=self.idempotency_ttl_s,
                )
                return bool(acquired)
            except Exception as exc:
                logger.warning("Redis acquire idempotency failed, fallback to memory: %r", exc)

        now = time.monotonic()
        existing = self._mem_executed.get(idempotency_key)
        if existing and now <= existing[0]:
            return False
        self._mem_executed[idempotency_key] = (now + self.idempotency_ttl_s, "EXECUTING")
        return True

    async def save_executed_result(self, idempotency_key: str, result_text: str) -> None:
        self._mem_executed[idempotency_key] = (
            time.monotonic() + self.idempotency_ttl_s,
            result_text,
        )
        if self._redis is not None:
            try:
                await self._redis.set(
                    self._idem_key(idempotency_key),
                    result_text,
                    ex=self.idempotency_ttl_s,
                )
            except Exception as exc:
                logger.warning("Redis save idempotency result failed: %r", exc)

    async def release_idempotency(self, idempotency_key: str) -> None:
        """建单明确失败/异常未落库时释放幂等锁，避免用户被锁死到 TTL 过期。"""
        self._mem_executed.pop(idempotency_key, None)
        if self._redis is not None:
            try:
                await self._redis.delete(self._idem_key(idempotency_key))
            except Exception as exc:
                logger.warning("Redis release idempotency failed: %r", exc)

    def clear_memory(self) -> None:
        """测试清理用。"""
        self._mem_pending.clear()
        self._mem_executed.clear()


from app.chat import redis as _default_redis  # noqa: E402

confirmation_manager = ConfirmationManager(redis_client=_default_redis)
