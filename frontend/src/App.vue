<script setup lang="ts">
import { marked } from "marked";
import { nextTick, onBeforeUnmount, onMounted, ref } from "vue";
import {
  ackNotifications,
  clearUserMemories,
  fetchNotifications,
  fetchSessionMessages,
  fetchSessions,
  fetchUserMemories,
  streamAgentChat,
} from "./api/client";
import type {
  ChatMessageItem,
  ConfirmationField,
  ConfirmationSummary,
  NotificationItem,
  SessionSummary,
  UserMemoryItem,
} from "./types/chat";

function createSessionId(): string {
  return `web-${Math.random().toString(36).slice(2, 10)}`;
}

function getOrCreateUserId(): string {
  const key = "shop_copilot_user_id";
  const existing = localStorage.getItem(key);
  if (existing) return existing;
  const created = `u-${Math.random().toString(36).slice(2, 10)}`;
  localStorage.setItem(key, created);
  return created;
}

const WELCOME_CARDS = [
  {
    icon: "🎁",
    title: "场景选品与送礼推荐",
    desc: "不知道具体商品名？按用途、送礼对象帮你精准挑款",
    prompt: "想给家里长辈挑一款能监测健康的礼物，有推荐吗？",
  },
  {
    icon: "📦",
    title: "查订单与推荐搭配",
    desc: "一次搞定订单进度查询与同类商品挑选",
    prompt: "帮我查下订单 SO202611240002 的状态，顺便推荐一款 200 元左右的耳机",
  },
  {
    icon: "📜",
    title: "售后服务与规则咨询",
    desc: "七天无理由、延保价格、运费险与赔付细则随时查",
    prompt: "延保服务一年多少钱？包含进水保修吗？",
  },
  {
    icon: "🔄",
    title: "自助办理退货退款",
    desc: "核对订单信息并经您本人确认后安全提交售后申请",
    prompt: "帮我把订单 SO202611240003 申请退货退款，原因是不想要了",
  },
];

const QUICK_PROMPTS = [
  "你们店里有什么电子产品卖吗？",
  "想给家里长辈挑一款能监测健康的礼物，有推荐吗？",
  "延保服务一年多少钱？包含进水保修吗？",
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
  create_order: "正在核对商品实时价格、库存与下单信息…",
  list_aftersales: "正在查询您的售后进度…",
  create_aftersale: "正在核对售后申请信息…",
  search_knowledge_base: "正在查阅店铺售后服务规则…",
};

const sessionId = ref<string>(createSessionId());
const userId = ref<string>(getOrCreateUserId());
const sessions = ref<SessionSummary[]>([]);
const messages = ref<ChatMessageItem[]>([]);
const notifications = ref<NotificationItem[]>([]);
const showMemoryModal = ref(false);
const userMemories = ref<UserMemoryItem[]>([]);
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

async function openMemoryModal() {
  userMemories.value = await fetchUserMemories(userId.value);
  showMemoryModal.value = true;
}

async function handleClearMemories() {
  await clearUserMemories(userId.value);
  userMemories.value = [];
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

let activeAbortController: AbortController | null = null;

function stopStreaming() {
  activeAbortController?.abort();
}

async function sendMessage(overrideText?: string) {
  const text = (overrideText ?? inputText.value).trim();
  if (!text || streaming.value) return;

  if (!overrideText) {
    inputText.value = "";
  }
  streaming.value = true;
  liveHint.value = "正在理解您的需求…";
  activeAbortController = new AbortController();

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
  // 从响应式数组取 Proxy 引用，保证 SSE 每个 delta 实时触发打字机重绘
  const assistantMsg = messages.value[messages.value.length - 1];
  await scrollToBottom();

  try {
    await streamAgentChat(sessionId.value, text, async (ev) => {
      if (ev.type === "memory_recalled") {
        assistantMsg.memoryRecalledCount = ev.count;
      } else if (ev.type === "tool_status") {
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
    }, activeAbortController.signal, userId.value);
  } catch (err) {
    liveHint.value = "";
    const isAbort =
      (err instanceof DOMException && err.name === "AbortError") ||
      (err instanceof Error && err.name === "AbortError");
    if (isAbort) {
      if (!assistantMsg.content.trim()) {
        assistantMsg.content = "已停止生成。";
      }
    } else {
      assistantMsg.content = `请求失败：${err instanceof Error ? err.message : String(err)}`;
    }
  } finally {
    activeAbortController = null;
    streaming.value = false;
    liveHint.value = "";
    await scrollToBottom();
    await refreshSidebar();
  }
}

function getConfirmationFields(summary: ConfirmationSummary): ConfirmationField[] {
  if (summary.fields && summary.fields.length > 0) {
    return summary.fields;
  }
  const fallback: ConfirmationField[] = [];
  if (summary.orderNo) fallback.push({ label: "订单号", value: summary.orderNo });
  if (summary.aftersaleType) fallback.push({ label: "售后类型", value: summary.aftersaleType });
  if (summary.reason) fallback.push({ label: "申请原因", value: summary.reason });
  return fallback;
}

async function handleConfirmationChoice(msg: ChatMessageItem, action: "confirm" | "cancel") {
  if (!msg.confirmation || msg.confirmation.resolved || streaming.value) return;
  msg.confirmation.resolved = action === "confirm" ? "confirmed" : "cancelled";
  const text =
    action === "confirm"
      ? msg.confirmation.summary.confirmCommand || "确认提交"
      : "取消";
  await sendMessage(text);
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
  window.addEventListener("beforeunload", stopStreaming);
  void refreshSidebar();
});

onBeforeUnmount(() => {
  window.removeEventListener("beforeunload", stopStreaming);
  stopStreaming();
});
</script>

<template>
  <div class="layout">
    <!-- 左侧：品牌、新建对话与历史会话 -->
    <aside class="sidebar">
      <div class="brand">
        <div class="brand-logo">🛍️</div>
        <div>
          <div class="brand-title">智购助手</div>
          <div class="brand-sub">7×24 在线导购与售后客服</div>
        </div>
      </div>

      <button class="new-chat-btn" @click="startNewSession">
        <span>＋</span>
        <span>开启新对话</span>
      </button>

      <div class="section-label">最近会话</div>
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
        <div v-if="sessions.length === 0" style="font-size: 12px; color: var(--text-muted); padding: 6px">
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

    <!-- 主对话区：纯净买家端购物客服体验 -->
    <main class="chat-main">
      <header class="topbar">
        <div style="display: flex; align-items: center; gap: 10px">
          <span class="topbar-title">智购客服助手</span>
          <span class="online-pill">
            <span class="online-dot" />
            在线服务中
          </span>
        </div>
        <button class="ghost-btn" @click="openMemoryModal">🧠 记忆偏好</button>
      </header>

      <!-- 记忆偏好查看弹窗 -->
      <div v-if="showMemoryModal" class="memory-modal-mask" @click.self="showMemoryModal = false">
        <div class="memory-modal">
          <div class="memory-modal-head">
            <strong>🧠 跨会话长期偏好记忆</strong>
            <button class="ghost-btn" @click="showMemoryModal = false">关闭</button>
          </div>
          <p class="memory-modal-sub">匿名访客标识：<code>{{ userId }}</code>（新开对话自动继承以下偏好）</p>
          <div v-if="userMemories.length === 0" class="memory-empty">
            暂无沉淀的长期偏好。在导购对话中告知预算、送礼对象或排斥项后将自动记录。
          </div>
          <div v-else class="memory-list">
            <div v-for="item in userMemories" :key="item.key" class="memory-item">
              <span class="memory-label">{{ item.label }}</span>
              <span class="memory-val">{{ item.value }}</span>
            </div>
          </div>
          <div class="memory-modal-foot">
            <button
              v-if="userMemories.length > 0"
              class="ghost-btn"
              style="color: #dc2626"
              @click="handleClearMemories"
            >
              清空全部偏好
            </button>
          </div>
        </div>
      </div>

      <!-- 订单状态主动通知横幅 -->
      <div v-if="notifications.length > 0" class="notif-banner">
        <span>{{ notifications[0].message }}</span>
        <button class="ghost-btn" @click="clearNotificationBanner">知道了</button>
      </div>

      <section ref="msgContainer" class="messages">
        <div class="messages-inner">
          <!-- 欢迎卡片 -->
          <div v-if="messages.length === 0" class="welcome-box">
            <div class="welcome-badge">✨ 智能导购 · 订单查询 · 售后保障</div>
            <h2>你好，有什么可以帮您？</h2>
            <p class="welcome-sub">
              告诉我您的预算、送礼需求或订单号，我来帮您挑选在售好物、核对物流进度或解答店铺规则。
            </p>
            <div class="welcome-cards">
              <button
                v-for="card in WELCOME_CARDS"
                :key="card.title"
                class="welcome-card"
                :disabled="streaming"
                @click="sendMessage(card.prompt)"
              >
                <div class="welcome-card-icon">{{ card.icon }}</div>
                <div class="welcome-card-title">{{ card.title }}</div>
                <div class="welcome-card-desc">{{ card.desc }}</div>
              </button>
            </div>
          </div>

          <!-- 对话流 -->
          <div v-for="(m, idx) in messages" :key="m.id" class="msg-group" :class="m.role">
            <div class="avatar" :class="m.role">
              {{ m.role === "assistant" ? "🛍️" : "👤" }}
            </div>

            <div class="msg-body">
              <div class="msg-sender">
                {{ m.role === "assistant" ? "智购助手" : "我" }}
                <span v-if="m.memoryRecalledCount" class="memory-badge">
                  🧠 已结合 {{ m.memoryRecalledCount }} 项历史偏好
                </span>
              </div>

              <div v-if="m.role === 'assistant'" class="bubble">
                <div
                  v-if="streaming && idx === messages.length - 1 && liveHint"
                  class="status-pill"
                >
                  <span class="pulse-dot" />
                  <span>{{ liveHint }}</span>
                </div>
                <div
                  v-if="m.content"
                  v-html="renderMarkdown(m.content)"
                />
                <span
                  v-if="streaming && idx === messages.length - 1 && !liveHint"
                  class="typing-cursor"
                />
              </div>
              <div v-else class="bubble">{{ m.content }}</div>

              <!-- 知识库引用出处 -->
              <div v-if="m.citations && m.citations.length > 0" class="citations-row">
                <span v-for="(c, cIdx) in m.citations" :key="cIdx" class="citation-tag">
                  📚 {{ c.title || c.doc_key }}
                </span>
              </div>

              <!-- 高危写操作通用二次确认卡片（下单 / 售后） -->
              <div v-if="m.confirmation && !m.confirmation.resolved" class="confirm-card">
                <div class="confirm-title">
                  {{ m.confirmation.summary.title || "🔐 请核对操作信息" }}
                </div>
                <div class="confirm-rows">
                  <div
                    v-for="field in getConfirmationFields(m.confirmation.summary)"
                    :key="field.label"
                    class="confirm-row"
                  >
                    <span>{{ field.label }}</span>
                    <strong>{{ field.value }}</strong>
                  </div>
                </div>
                <div class="confirm-actions">
                  <button
                    class="btn-confirm"
                    :disabled="streaming"
                    @click="handleConfirmationChoice(m, 'confirm')"
                  >
                    {{ m.confirmation.summary.confirmLabel || "确认提交" }}
                  </button>
                  <button
                    class="btn-cancel"
                    :disabled="streaming"
                    @click="handleConfirmationChoice(m, 'cancel')"
                  >
                    取消
                  </button>
                </div>
              </div>
            </div>
          </div>
        </div>
      </section>

      <div class="composer-wrap">
        <footer class="composer">
          <textarea
            v-model="inputText"
            rows="1"
            placeholder="请输入您的问题，例如：推荐一款 200 元左右的耳机（Enter 发送）…"
            :disabled="streaming"
            @keydown="handleKeydown"
          />
          <button
            v-if="streaming"
            class="stop-btn"
            type="button"
            @click="stopStreaming"
          >
            停止生成
          </button>
          <button
            v-else
            class="send-btn"
            :disabled="!inputText.trim()"
            @click="sendMessage()"
          >
            发送
          </button>
        </footer>
      </div>
    </main>
  </div>
</template>
