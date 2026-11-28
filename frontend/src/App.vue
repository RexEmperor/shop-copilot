<script setup lang="ts">
import { marked } from "marked";
import { nextTick, onMounted, ref } from "vue";
import {
  ackNotifications,
  fetchNotifications,
  fetchSessionMessages,
  fetchSessions,
  streamAgentChat,
} from "./api/client";
import type {
  ChatMessageItem,
  NotificationItem,
  SessionSummary,
} from "./types/chat";

function createSessionId(): string {
  return `web-${Math.random().toString(36).slice(2, 10)}`;
}

const QUICK_PROMPTS = [
  "你们店里有什么电子产品卖吗？",
  "想给家里长辈挑一款能监测健康的礼物，有推荐吗？",
  "延保服务一年多少钱？包含进水保修吗？",
  "帮我查下订单 SO202611240002 的状态，顺便推荐一款 200 元左右的耳机",
  "帮我把订单 SO202611240003 申请退货退款，原因是不想要了",
];

// 买家视角友好状态文案（不暴露内部技术术语）
const TOOL_FRIENDLY_STATUS: Record<string, string> = {
  list_categories: "正在查看店铺在售品类…",
  search_products: "正在为您挑选匹配商品…",
  semantic_search_products: "正在按您的需求匹配商品…",
  get_product_detail: "正在核对商品最新价格与库存…",
  list_orders: "正在查询您的订单记录…",
  get_order_detail: "正在核对订单详情与物流进度…",
  list_aftersales: "正在查询您的售后进度…",
  create_aftersale: "正在核对售后申请信息…",
  search_knowledge_base: "正在查阅店铺售后服务规则…",
};

const sessionId = ref<string>(createSessionId());
const sessions = ref<SessionSummary[]>([]);
const messages = ref<ChatMessageItem[]>([]);
const notifications = ref<NotificationItem[]>([]);
const inputText = ref("");
const streaming = ref(false);
const liveHint = ref("");
const msgContainer = ref<HTMLElement | null>(null);

function renderMarkdown(text: string): string {
  return marked.parse(text || "", { async: false, breaks: true }) as string;
}

async function scrollToBottom() {
  await nextTick();
  if (msgContainer.value) {
    msgContainer.value.scrollTop = msgContainer.value.scrollHeight;
  }
}

async function refreshSidebar() {
  try {
    sessions.value = await fetchSessions(25);
  } catch {
    // 忽略初次无库连接波动
  }
  notifications.value = await fetchNotifications();
}

async function selectSession(sid: string) {
  if (streaming.value) return;
  sessionId.value = sid;
  try {
    const rows = await fetchSessionMessages(sid);
    messages.value = rows.map((r) => ({
      id: `db-${r.id}`,
      role: r.role,
      content: r.content,
    }));
  } catch {
    messages.value = [];
  }
  await scrollToBottom();
}

function startNewSession() {
  if (streaming.value) return;
  sessionId.value = createSessionId();
  messages.value = [];
}

async function sendMessage(overrideText?: string) {
  const text = (overrideText ?? inputText.value).trim();
  if (!text || streaming.value) return;

  if (!overrideText) {
    inputText.value = "";
  }
  streaming.value = true;
  liveHint.value = "正在理解您的需求…";

  messages.value.push({
    id: `u-${Date.now()}`,
    role: "user",
    content: text,
  });

  messages.value.push({
    id: `a-${Date.now()}`,
    role: "assistant",
    content: "",
    citations: [],
    confirmation: null,
  });
  // 关键：从响应式数组中取 Proxy 引用，确保 SSE 每个 delta 实时触发打字机重绘
  const assistantMsg = messages.value[messages.value.length - 1];
  await scrollToBottom();

  try {
    await streamAgentChat(sessionId.value, text, async (ev) => {
      if (ev.type === "tool_status") {
        // 清空模型调用工具前偶发的过渡文字
        assistantMsg.content = "";
        liveHint.value = TOOL_FRIENDLY_STATUS[ev.name] || "正在为您查询信息…";
      } else if (ev.type === "citations" && ev.citations.length) {
        assistantMsg.citations = [...(assistantMsg.citations || []), ...ev.citations];
      } else if (ev.type === "confirmation_required") {
        assistantMsg.confirmation = {
          confirm_id: ev.confirm_id,
          summary: ev.summary,
        };
      } else if (ev.type === "delta") {
        liveHint.value = "";
        assistantMsg.content += ev.content;
        await scrollToBottom();
      } else if (ev.type === "final") {
        liveHint.value = "";
        assistantMsg.content = ev.content || assistantMsg.content;
        if (ev.citations?.length) {
          assistantMsg.citations = ev.citations;
        }
        if (ev.pending_confirmation) {
          assistantMsg.confirmation = ev.pending_confirmation;
        }
      } else if (ev.type === "error") {
        liveHint.value = "";
        assistantMsg.content = `请求异常：${ev.message}`;
      }
    });
  } catch (err) {
    liveHint.value = "";
    assistantMsg.content = `请求失败：${err instanceof Error ? err.message : String(err)}`;
  } finally {
    streaming.value = false;
    liveHint.value = "";
    await scrollToBottom();
    await refreshSidebar();
  }
}

async function handleConfirmationChoice(msg: ChatMessageItem, choice: "确认提交" | "取消") {
  if (!msg.confirmation || msg.confirmation.resolved || streaming.value) return;
  msg.confirmation.resolved = choice === "确认提交" ? "confirmed" : "cancelled";
  await sendMessage(choice);
}

async function clearNotificationBanner() {
  await ackNotifications();
  notifications.value = [];
}

function handleKeydown(e: KeyboardEvent) {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    void sendMessage();
  }
}

onMounted(() => {
  void refreshSidebar();
});
</script>

<template>
  <div class="layout">
    <!-- 左侧：会话管理与快捷体验 -->
    <aside class="sidebar">
      <div class="brand">
        <div class="brand-logo">🛒</div>
        <div>
          <div class="brand-title">智购助手</div>
          <div class="brand-sub">7×24 在线导购与售后客服</div>
        </div>
      </div>

      <button class="new-chat-btn" @click="startNewSession">+ 新建对话</button>

      <div class="section-label">历史会话</div>
      <div class="session-list">
        <button
          v-for="s in sessions"
          :key="s.session_id"
          class="session-item"
          :class="{ active: s.session_id === sessionId }"
          :title="s.title"
          @click="selectSession(s.session_id)"
        >
          {{ s.title }}
        </button>
        <div v-if="sessions.length === 0" style="font-size: 12px; color: var(--text-muted)">
          暂无历史会话
        </div>
      </div>

      <div class="section-label">猜你想问</div>
      <div class="quick-prompts">
        <button
          v-for="p in QUICK_PROMPTS"
          :key="p"
          class="quick-chip"
          :disabled="streaming"
          @click="sendMessage(p)"
        >
          {{ p }}
        </button>
      </div>
    </aside>

    <!-- 主工作区：纯净买家端购物客服界面 -->
    <main class="chat-main">
      <header class="topbar">
        <div style="display: flex; align-items: center; gap: 10px">
          <strong>智购客服助手</strong>
          <span class="session-pill">在线服务中</span>
        </div>
      </header>

      <!-- RocketMQ 订单状态主动播报横幅 -->
      <div v-if="notifications.length > 0" class="notif-banner">
        <span>{{ notifications[0].message }}</span>
        <button class="ghost-btn" @click="clearNotificationBanner">知道了</button>
      </div>

      <section ref="msgContainer" class="messages">
        <div v-if="messages.length === 0" class="empty-state">
          <h2>你好，我是智购助手 👋</h2>
          <p>
            我可以帮你挑选商品、查询订单与物流进度、办理售后退款，以及解答店铺售后规则。
            点击左侧“猜你想问”或直接输入问题即可开始。
          </p>
        </div>

        <div v-for="(m, idx) in messages" :key="m.id" class="msg-row" :class="m.role">
          <div
            v-if="m.role === 'assistant'"
            class="bubble"
          >
            <div
              v-if="streaming && idx === messages.length - 1 && liveHint"
              class="status-hint"
            >
              ⏳ {{ liveHint }}
            </div>
            <div v-html="renderMarkdown(m.content || (streaming && idx === messages.length - 1 ? '' : ''))" />
          </div>
          <div v-else class="bubble">{{ m.content }}</div>

          <!-- 知识库引用出处（买家可核对规则来源） -->
          <div v-if="m.citations && m.citations.length > 0" class="citations-row">
            <span v-for="(c, cIdx) in m.citations" :key="cIdx" class="citation-tag">
              📚 参考规则：{{ c.title || c.doc_key }}
            </span>
          </div>

          <!-- 资金操作二次确认交互卡片 -->
          <div v-if="m.confirmation && !m.confirmation.resolved" class="confirm-card">
            <div class="confirm-title">🔐 请确认售后申请信息</div>
            <div>订单号：{{ m.confirmation.summary.orderNo }}</div>
            <div>售后类型：{{ m.confirmation.summary.aftersaleType }}</div>
            <div>售后原因：{{ m.confirmation.summary.reason }}</div>
            <div class="confirm-actions">
              <button
                class="btn-confirm"
                :disabled="streaming"
                @click="handleConfirmationChoice(m, '确认提交')"
              >
                确认提交
              </button>
              <button
                class="btn-cancel"
                :disabled="streaming"
                @click="handleConfirmationChoice(m, '取消')"
              >
                取消
              </button>
            </div>
          </div>
        </div>
      </section>

      <footer class="composer">
        <textarea
          v-model="inputText"
          rows="1"
          placeholder="请输入您的问题（Enter 发送，Shift+Enter 换行）…"
          :disabled="streaming"
          @keydown="handleKeydown"
        />
        <button class="send-btn" :disabled="streaming || !inputText.trim()" @click="sendMessage()">
          {{ streaming ? "回复中…" : "发送" }}
        </button>
      </footer>
    </main>
  </div>
</template>
