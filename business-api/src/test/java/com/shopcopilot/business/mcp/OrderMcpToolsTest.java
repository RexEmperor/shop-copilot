package com.shopcopilot.business.mcp;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.mockito.Mockito.when;

import com.shopcopilot.business.common.BusinessException;
import com.shopcopilot.business.mcp.McpModels.McpOrderItem;
import com.shopcopilot.business.mcp.McpModels.McpPageData;
import com.shopcopilot.business.order.dto.OrderCreateRequest;
import com.shopcopilot.business.order.service.OrderService;
import com.shopcopilot.business.order.vo.OrderVO;
import java.time.LocalDateTime;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.Mock;
import org.mockito.junit.jupiter.MockitoExtension;
import org.springframework.http.HttpStatus;

@ExtendWith(MockitoExtension.class)
class OrderMcpToolsTest {

    @Mock
    private OrderService orderService;

    private OrderMcpTools tools;

    @BeforeEach
    void setUp() {
        tools = new OrderMcpTools(orderService);
    }

    @Test
    @DisplayName("list_orders 拦截非法状态码，get_order_detail 返回完整金额格式化结果")
    void should_validateOrderStatus_andFormatOrderDetail() {
        McpToolResponse<McpPageData<McpOrderItem>> bad = tools.listOrders(null, 9, 1, 10);
        assertFalse(bad.success());
        assertEquals(400, bad.code());
        verifyNoInteractions(orderService);

        LocalDateTime now = LocalDateTime.of(2026, 11, 26, 10, 0, 0);
        OrderVO order = new OrderVO(
            2L, "SO202611240002", 10001L, 2L, "智能手表 S2",
            89900L, 1, 89900L, 1, "已支付", 0,
            "郭克", "13800000001", "北京市朝阳区示例路1号",
            now, now, null, null, null, now);
        when(orderService.getById(2L)).thenReturn(order);

        McpToolResponse<McpOrderItem> detail = tools.getOrderDetail(2L);
        assertTrue(detail.success());
        assertEquals("899.00", detail.data().unitPriceYuan());
        assertEquals("899.00", detail.data().totalAmountYuan());
        assertEquals("已支付", detail.data().statusText());
    }

    @Test
    @DisplayName("create_order 拦截非法参数，不穿透到 OrderService")
    void should_rejectInvalidCreateOrderParams() {
        assertEquals(400, tools.createOrder(0L, 1, "郭克", "13912345678", "北京市海淀区中关村1号").code());
        assertEquals(400, tools.createOrder(1L, 0, "郭克", "13912345678", "北京市海淀区中关村1号").code());
        assertEquals(400, tools.createOrder(1L, 100, "郭克", "13912345678", "北京市海淀区中关村1号").code());
        assertEquals(400, tools.createOrder(1L, 1, "  ", "13912345678", "北京市海淀区中关村1号").code());
        assertEquals(400, tools.createOrder(1L, 1, "郭克", "待填写", "北京市海淀区中关村1号").code());
        assertEquals(400, tools.createOrder(1L, 1, "郭克", "13912345678", "").code());
        verifyNoInteractions(orderService);
    }

    @Test
    @DisplayName("create_order 正常建单并返回格式化金额，库存不足返回 409")
    void should_createOrder_andMapConflictErrors() {
        LocalDateTime now = LocalDateTime.of(2026, 12, 3, 23, 10, 0);
        OrderVO created = new OrderVO(
            18L, "O202612030001", 10001L, 1L, "无线蓝牙耳机 Pro",
            19900L, 2, 39800L, 0, "待支付", 0,
            "林晓", "13912345678", "上海市浦东新区张江路88号",
            now, null, null, null, null, now);
        when(orderService.create(any(OrderCreateRequest.class))).thenReturn(created);

        McpToolResponse<McpOrderItem> ok = tools.createOrder(
            1L, 2, " 林晓 ", " 13912345678 ", " 上海市浦东新区张江路88号 ");
        assertTrue(ok.success());
        assertEquals("O202612030001", ok.data().orderNo());
        assertEquals("199.00", ok.data().unitPriceYuan());
        assertEquals("398.00", ok.data().totalAmountYuan());
        assertEquals("待支付", ok.data().statusText());
        verify(orderService).create(
            new OrderCreateRequest(1L, 2, "林晓", "13912345678", "上海市浦东新区张江路88号"));

        when(orderService.create(any(OrderCreateRequest.class)))
            .thenThrow(new BusinessException(HttpStatus.CONFLICT, "商品库存不足或已下架"));
        McpToolResponse<McpOrderItem> conflict = tools.createOrder(
            1L, 50, "林晓", "13912345678", "上海市浦东新区张江路88号");
        assertFalse(conflict.success());
        assertEquals(409, conflict.code());
        assertEquals("商品库存不足或已下架", conflict.message());
    }
}
