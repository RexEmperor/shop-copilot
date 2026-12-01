import type {
  MetricsSnapshot,
  NotificationItem,
  SessionSummary,
  StreamEvent,
  UserMemoryItem,
} from "../types/chat";

const API_BASE = (import.meta.env.VITE_API_BASE as string | undefined) || "";

export async function fetchSessions(limit = 30): Promise<SessionSummary[]> {
  const res = await fetch(`${API_BASE}/api/sessions?limit=${limit}`);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data = await res.json();
  return data.items || [];
}

export async function fetchSessionMessages(
  sessionId: string
): Promise<Array<{ id: number; role: "user" | "assistant"; content: string; elapsed_ms?: number }>> {
  const res = await fetch(`${API_BASE}/api/sessions/${encodeURIComponent(sessionId)}/messages`);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data = await res.json();
  return data.items || [];
}

export async function fetchNotifications(userId = 10001): Promise<NotificationItem[]> {
  const res = await fetch(`${API_BASE}/api/notifications?user_id=${userId}`);
  if (!res.ok) return [];
  const data = await res.json();
  return data.items || [];
}

export async function ackNotifications(userId = 10001): Promise<void> {
  await fetch(`${API_BASE}/api/notifications/ack?user_id=${userId}`, { method: "POST" });
}

export async function fetchMetrics(): Promise<MetricsSnapshot | null> {
  try {
    const res = await fetch(`${API_BASE}/api/metrics`);
    if (!res.ok) return null;
    return await res.json();
  } catch {
    return null;
  }
}

export async function fetchUserMemories(userId: string): Promise<UserMemoryItem[]> {
  try {
    const res = await fetch(`${API_BASE}/api/memory/${encodeURIComponent(userId)}`);
    if (!res.ok) return [];
    const data = await res.json();
    return data.items || [];
  } catch {
    return [];
  }
}

export async function clearUserMemories(userId: string): Promise<void> {
  await fetch(`${API_BASE}/api/memory/${encodeURIComponent(userId)}`, { method: "DELETE" });
}

export async function streamAgentChat(
  sessionId: string,
  message: string,
  onEvent: (ev: StreamEvent) => void,
  signal?: AbortSignal,
  userId?: string
): Promise<void> {
  const res = await fetch(`${API_BASE}/api/agent-chat/stream`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId, message, user_id: userId }),
    signal,
  });
  if (!res.ok || !res.body) {
    throw new Error(`流式请求失败: HTTP ${res.status}`);
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    const blocks = buffer.split("\n\n");
    buffer = blocks.pop() || "";
    for (const block of blocks) {
      const line = block
        .split("\n")
        .find((l) => l.startsWith("data:"));
      if (!line) continue;
      const raw = line.slice(5).trim();
      if (!raw) continue;
      try {
        onEvent(JSON.parse(raw) as StreamEvent);
      } catch {
        // 忽略非 JSON 心跳行
      }
    }
  }
}
