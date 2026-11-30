<script setup lang="ts">
import { computed, onMounted, ref } from "vue";

interface EvalRunItem {
  run_id: string;
  dataset_version: string;
  git_commit: string;
  mode: string;
  status: string;
  total_cases: number;
  passed_cases: number;
  pass_rate: number;
  route_acc: number;
  tool_acc: number;
  fact_acc: number;
  citation_rate: number | null;
  faithfulness_rate: number | null;
  hallucination_rate: number | null;
  avg_elapsed_s: number;
  p95_elapsed_s: number;
  total_tokens: number;
  failure_taxonomy: Record<string, number>;
  ablation: Record<string, any>;
  gate_status: "PASSED" | "BLOCKED";
  gate_reasons: string[];
  created_at: string;
}

interface EvalCaseDetail {
  case_id: string;
  category: string;
  description: string;
  query: string;
  passed: boolean;
  failure_tag: string | null;
  failure_label: string;
  reasons: string[];
  elapsed_s: number;
  total_tokens: number;
  cache_hit: boolean;
  actual: {
    route?: string;
    tools_called?: string[];
    content?: string;
    blocked_by_guardrail?: string | null;
    pending_confirmation?: any;
  };
  judge: { faithful: boolean; hallucinated: boolean; reason: string } | null;
}

interface BadcaseItem {
  id: number;
  session_id: string;
  user_query: string;
  assistant_reply: string;
  actual_route: string;
  tools_called: string[];
  capture_reason: string;
  hit_count: number;
  ai_draft: {
    category?: string;
    description?: string;
    expected_routes?: string[];
    must_contain_any?: string[];
    expect_citation?: boolean;
    reason?: string;
  } | null;
  elapsed_s: number;
  status: string;
  promoted_case_id: string | null;
  created_at: string;
}

const activeTab = ref<"runs" | "diff" | "inspector" | "badcases">("runs");
const loading = ref(false);
const toastMsg = ref("");

const totalGoldenCases = ref(0);
const promotedCount = ref(0);
const pendingBadcasesCount = ref(0);
const configSnapshot = ref<Record<string, any>>({});
const taxonomyLabels = ref<Record<string, string>>({});
const runs = ref<EvalRunItem[]>([]);

// Inspector state
const selectedRunId = ref("");
const runCases = ref<EvalCaseDetail[]>([]);
const filterOnlyFailed = ref(false);
const filterTag = ref("");
const expandedCaseId = ref<string | null>(null);
const replayingId = ref<string | null>(null);
const replayResult = ref<Record<string, EvalCaseDetail>>({});

// Diff state
const diffBaseId = ref("");
const diffTargetId = ref("");
const diffReport = ref<any | null>(null);

// Badcase flywheel state
const badcases = ref<BadcaseItem[]>([]);
const newFlagQuery = ref("");
const newFlagReply = ref("");
const promoteRoute = ref<Record<number, string>>({});
const promoteKeywords = ref<Record<number, string>>({});
const draftingId = ref<number | null>(null);

async function generateAiDraft(bc: BadcaseItem) {
  draftingId.value = bc.id;
  try {
    const res = await fetch(`/api/eval/badcases/${bc.id}/ai-draft`, { method: "POST" });
    if (res.ok) {
      const data = await res.json();
      const d = data.draft || {};
      if (Array.isArray(d.expected_routes) && d.expected_routes.length) {
        promoteRoute.value = { ...promoteRoute.value, [bc.id]: d.expected_routes[0] };
      }
      if (Array.isArray(d.must_contain_any)) {
        promoteKeywords.value = {
          ...promoteKeywords.value,
          [bc.id]: d.must_contain_any.join(","),
        };
      }
      showToast(`AI 已预填草稿：${d.reason || d.description || "请核对后转正"}`);
    }
  } finally {
    draftingId.value = null;
  }
}

const latestCompletedRun = computed(() =>
  runs.value.find((r) => r.status === "COMPLETED") || runs.value[0] || null
);

const filteredCases = computed(() => {
  return runCases.value.filter((c) => {
    if (filterOnlyFailed.value && c.passed) return false;
    if (filterTag.value && c.failure_tag !== filterTag.value) return false;
    return true;
  });
});

function showToast(msg: string) {
  toastMsg.value = msg;
  setTimeout(() => {
    if (toastMsg.value === msg) toastMsg.value = "";
  }, 4000);
}

async function loadOverview() {
  loading.value = true;
  try {
    const res = await fetch("/api/eval/overview");
    const data = await res.json();
    totalGoldenCases.value = data.total_golden_cases || 0;
    promotedCount.value = data.promoted_from_online || 0;
    pendingBadcasesCount.value = data.pending_badcases || 0;
    configSnapshot.value = data.config_snapshot || {};
    taxonomyLabels.value = data.taxonomy_labels || {};
    runs.value = data.runs || [];

    if (!selectedRunId.value && runs.value.length > 0) {
      const v1 = runs.value.find((r) => r.dataset_version === "v1") || runs.value[0];
      selectedRunId.value = v1.run_id;
      await loadRunDetail(selectedRunId.value);
    }
    if (runs.value.length >= 2 && (!diffBaseId.value || !diffTargetId.value)) {
      diffTargetId.value = runs.value[0].run_id;
      diffBaseId.value = runs.value[1].run_id;
    }
  } finally {
    loading.value = false;
  }
}

async function loadRunDetail(runId: string) {
  if (!runId) return;
  selectedRunId.value = runId;
  const res = await fetch(`/api/eval/runs/${encodeURIComponent(runId)}`);
  if (!res.ok) return;
  const data = await res.json();
  runCases.value = data.cases || [];
}

async function openInspectorForRun(runId: string, onlyFailed = false) {
  filterOnlyFailed.value = onlyFailed;
  filterTag.value = "";
  await loadRunDetail(runId);
  activeTab.value = "inspector";
}

async function runDiff() {
  if (!diffBaseId.value || !diffTargetId.value) return;
  const res = await fetch(
    `/api/eval/diff?base=${encodeURIComponent(diffBaseId.value)}&target=${encodeURIComponent(diffTargetId.value)}`
  );
  if (res.ok) {
    diffReport.value = await res.json();
  }
}

async function triggerEvalSubset(opts: { category?: string; retryFailedFrom?: string }) {
  const res = await fetch("/api/eval/runs/trigger", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      category: opts.category || null,
      retry_failed_from: opts.retryFailedFrom || null,
      baseline_run_id: latestCompletedRun.value?.run_id || null,
      concurrency: 3,
      async_run: true,
    }),
  });
  if (res.ok) {
    showToast("已在后台启动评测任务，稍后点击「刷新数据」查看完成结果");
    await loadOverview();
  }
}

async function replayCase(caseId: string) {
  replayingId.value = caseId;
  try {
    const res = await fetch("/api/eval/replay", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ case_id: caseId, no_judge: false }),
    });
    if (res.ok) {
      const data = (await res.json()) as EvalCaseDetail;
      replayResult.value = { ...replayResult.value, [caseId]: data };
      expandedCaseId.value = caseId;
      showToast(`单题 ${caseId} 重放完成：${data.passed ? "PASS" : "FAIL"} (${data.elapsed_s}s)`);
    }
  } finally {
    replayingId.value = null;
  }
}

async function loadBadcases() {
  const res = await fetch("/api/eval/badcases");
  if (res.ok) {
    const data = await res.json();
    badcases.value = data.items || [];
  }
}

async function submitManualBadcase() {
  if (!newFlagQuery.value.trim()) return;
  const res = await fetch("/api/eval/badcases/flag", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      session_id: `manual-${Date.now().toString(36)}`,
      user_query: newFlagQuery.value.trim(),
      assistant_reply: newFlagReply.value.trim(),
      actual_route: "product_qa",
      capture_reason: "manual_flag",
    }),
  });
  if (res.ok) {
    newFlagQuery.value = "";
    newFlagReply.value = "";
    showToast("已录入 Badcase 候选池");
    await loadBadcases();
    await loadOverview();
  }
}

async function promoteItem(bc: BadcaseItem) {
  const route = (promoteRoute.value[bc.id] || bc.actual_route || "product_qa").trim();
  const kwRaw = promoteKeywords.value[bc.id] || "";
  const keywords = kwRaw
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  const res = await fetch(`/api/eval/badcases/${bc.id}/promote`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      category: route === "guide" ? "guide" : route === "order_aftersale" ? "order_aftersale" : "policy_rag",
      description: `线上回流(${bc.capture_reason})`,
      expected_routes: [route],
      must_contain_any: keywords,
      expect_citation: route === "product_qa",
    }),
  });
  if (res.ok) {
    const data = await res.json();
    showToast(`已转正入金标集：${data.promoted_case_id}`);
    await loadBadcases();
    await loadOverview();
  }
}

async function ignoreItem(id: number) {
  await fetch(`/api/eval/badcases/${id}/ignore`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ note: "研发审核忽略" }),
  });
  await loadBadcases();
  await loadOverview();
}

function fmtDelta(v: number | null | undefined, suffix = "%") {
  if (v === null || v === undefined) return "-";
  return `${v > 0 ? "+" : ""}${v}${suffix}`;
}

onMounted(async () => {
  await loadOverview();
  await loadBadcases();
  if (diffBaseId.value && diffTargetId.value) {
    await runDiff();
  }
});
</script>

<template>
  <div class="eval-shell">
    <header class="eval-header">
      <div>
        <h1 class="eval-title">Shop Copilot · AI 评测与数据飞轮中台</h1>
        <p class="eval-sub">
          L1 确定性门禁 · L2 Warm-up 检索消融 · L3 证据锚定 LLM-as-Judge · 线上 Badcase 回流闭环（研发内部隔离视图）
        </p>
      </div>
      <div class="cfg-bar">
        <span class="cfg-pill">prompt={{ configSnapshot.prompt_version || "v1" }}</span>
        <span class="cfg-pill">rrf_k={{ configSnapshot.rag_rrf_k ?? 60 }}</span>
        <span class="cfg-pill">policy_score≥{{ configSnapshot.rag_policy_min_vector_score ?? 0.55 }}</span>
        <span class="cfg-pill">sem_cache≥{{ configSnapshot.semantic_cache_threshold ?? 0.94 }}</span>
      </div>
    </header>

    <div
      v-if="toastMsg"
      class="panel-card"
      style="background: #eef2ff; border-color: #c7d2fe; color: #3730a3; padding: 10px 16px; font-size: 13px; font-weight: 600"
    >
      {{ toastMsg }}
    </div>

    <!-- 顶部核心 KPI -->
    <section class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label">金标回归集规模 (v2)</div>
        <div class="kpi-val">{{ totalGoldenCases }} 题</div>
        <div class="kpi-foot">含线上回流转正 {{ promotedCount }} 题</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">最近批次综合通过率</div>
        <div class="kpi-val">{{ latestCompletedRun ? `${latestCompletedRun.pass_rate}%` : "-" }}</div>
        <div class="kpi-foot">
          {{ latestCompletedRun ? `${latestCompletedRun.passed_cases}/${latestCompletedRun.total_cases} (${latestCompletedRun.run_id})` : "暂无记录" }}
        </div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">LLM-as-Judge 幻觉率</div>
        <div class="kpi-val" style="color: var(--green)">
          {{ latestCompletedRun?.hallucination_rate != null ? `${latestCompletedRun.hallucination_rate}%` : "0.0%" }}
        </div>
        <div class="kpi-foot">发布红线要求 = 0.0%</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">最近门禁状态</div>
        <div class="kpi-val">
          <span
            v-if="latestCompletedRun"
            class="badge"
            :class="latestCompletedRun.gate_status === 'PASSED' ? 'badge-pass' : 'badge-fail'"
          >
            {{ latestCompletedRun.gate_status }}
          </span>
          <span v-else>-</span>
        </div>
        <div class="kpi-foot">平均耗时 {{ latestCompletedRun?.avg_elapsed_s ?? "-" }}s / P95 {{ latestCompletedRun?.p95_elapsed_s ?? "-" }}s</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">待审核线上 Badcase</div>
        <div class="kpi-val" :style="{ color: pendingBadcasesCount > 0 ? 'var(--amber)' : 'var(--text)' }">
          {{ pendingBadcasesCount }} 条
        </div>
        <div class="kpi-foot">自动捕获降级 / 工具失败 / 慢响应</div>
      </div>
    </section>

    <!-- 导航 Tab -->
    <nav class="tab-bar">
      <button class="tab-btn" :class="{ active: activeTab === 'runs' }" @click="activeTab = 'runs'">
        1. 实验批次与门禁总览
      </button>
      <button class="tab-btn" :class="{ active: activeTab === 'diff' }" @click="activeTab = 'diff'; runDiff()">
        2. Baseline 回归对比 (Diff)
      </button>
      <button class="tab-btn" :class="{ active: activeTab === 'inspector' }" @click="activeTab = 'inspector'">
        3. 失败归因与单题沙盒重放
      </button>
      <button class="tab-btn" :class="{ active: activeTab === 'badcases' }" @click="activeTab = 'badcases'; loadBadcases()">
        4. 线上 Badcase 飞轮池 ({{ pendingBadcasesCount }})
      </button>
      <div style="flex: 1" />
      <button class="btn" :disabled="loading" @click="loadOverview(); loadBadcases()">刷新数据</button>
    </nav>

    <!-- Tab 1: Runs & Gate -->
    <section v-if="activeTab === 'runs'" class="panel-card">
      <div class="panel-head">
        <h2 class="panel-title">靶向回归触发器 & 历次实验台账</h2>
        <div style="display: flex; gap: 8px; flex-wrap: wrap">
          <button class="btn btn-primary" @click="triggerEvalSubset({ category: 'security_guardrail' })">
            ▶ 跑安全护栏攻防 (5题)
          </button>
          <button class="btn" @click="triggerEvalSubset({ category: 'write_confirmation' })">
            ▶ 跑售后二次确认沙盒 (5题)
          </button>
          <button class="btn" @click="triggerEvalSubset({ category: 'semantic_cache' })">
            ▶ 跑语义缓存同义集 (5题)
          </button>
          <button class="btn" @click="triggerEvalSubset({ retryFailedFrom: '0505d1' })">
            ↻ 仅重跑 v1 失败题 (5题)
          </button>
        </div>
      </div>

      <table class="data-table">
        <thead>
          <tr>
            <th>Run ID</th>
            <th>数据集 / 模式</th>
            <th>Commit</th>
            <th>通过率</th>
            <th>路由 / 工具 / 事实</th>
            <th>幻觉率</th>
            <th>均耗时 (P95)</th>
            <th>Token</th>
            <th>门禁判定</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="r in runs" :key="r.run_id">
            <td class="mono" style="font-weight: 700">{{ r.run_id }}</td>
            <td>
              <span class="badge badge-neutral">{{ r.dataset_version }}</span>
              <span style="margin-left: 6px; color: var(--muted)">{{ r.mode }}</span>
            </td>
            <td class="mono">{{ r.git_commit }}</td>
            <td>
              <strong>{{ r.pass_rate }}%</strong>
              <span style="color: var(--muted)"> ({{ r.passed_cases }}/{{ r.total_cases }})</span>
            </td>
            <td>{{ r.route_acc }}% / {{ r.tool_acc }}% / {{ r.fact_acc }}%</td>
            <td>{{ r.hallucination_rate != null ? `${r.hallucination_rate}%` : "-" }}</td>
            <td>{{ r.avg_elapsed_s }}s ({{ r.p95_elapsed_s }}s)</td>
            <td class="mono">{{ r.total_tokens.toLocaleString() }}</td>
            <td>
              <span v-if="r.status === 'RUNNING'" class="badge badge-warn">RUNNING</span>
              <span v-else class="badge" :class="r.gate_status === 'PASSED' ? 'badge-pass' : 'badge-fail'">
                {{ r.gate_status }}
              </span>
            </td>
            <td>
              <button class="btn" style="padding: 4px 10px; font-size: 12px" @click="openInspectorForRun(r.run_id, false)">
                查看明细
              </button>
              <button
                v-if="r.total_cases > r.passed_cases"
                class="btn"
                style="padding: 4px 10px; font-size: 12px; margin-left: 6px"
                @click="openInspectorForRun(r.run_id, true)"
              >
                失败归因 ({{ r.total_cases - r.passed_cases }})
              </button>
            </td>
          </tr>
        </tbody>
      </table>
    </section>

    <!-- Tab 2: Regression Diff -->
    <section v-if="activeTab === 'diff'" class="panel-card">
      <div class="panel-head">
        <h2 class="panel-title">Baseline vs Candidate 版本回归对比矩阵</h2>
        <div style="display: flex; align-items: center; gap: 10px">
          <span style="font-size: 13px; color: var(--muted)">基线 (Base):</span>
          <select v-model="diffBaseId" class="select-input">
            <option v-for="r in runs" :key="r.run_id" :value="r.run_id">
              {{ r.run_id }} ({{ r.dataset_version }} · {{ r.pass_rate }}%)
            </option>
          </select>
          <span style="font-size: 13px; color: var(--muted)">对比批次 (Target):</span>
          <select v-model="diffTargetId" class="select-input">
            <option v-for="r in runs" :key="r.run_id" :value="r.run_id">
              {{ r.run_id }} ({{ r.dataset_version }} · {{ r.pass_rate }}%)
            </option>
          </select>
          <button class="btn btn-primary" @click="runDiff">计算回归差异</button>
        </div>
      </div>

      <div v-if="diffReport">
        <div class="cfg-bar" style="margin-bottom: 12px">
          <span class="badge badge-neutral">共同覆盖: {{ diffReport.shared_cases }} 题</span>
          <span class="badge badge-neutral">Δ 通过率: {{ fmtDelta(diffReport.metrics_delta.pass_rate_delta) }}</span>
          <span class="badge badge-neutral">Δ 路由率: {{ fmtDelta(diffReport.metrics_delta.route_acc_delta) }}</span>
          <span class="badge badge-neutral">Δ 均耗时: {{ fmtDelta(diffReport.metrics_delta.avg_elapsed_s_delta, "s") }}</span>
          <span class="badge badge-neutral">新增扩充用例: {{ diffReport.new_cases_count }} 题</span>
        </div>

        <div class="diff-grid">
          <div class="diff-col" style="border-top: 3px solid var(--green)">
            <h3 style="margin: 0 0 10px; font-size: 14px; color: var(--green)">
              Fixed 已修复项 ({{ diffReport.fixed_count }})
            </h3>
            <div v-if="diffReport.fixed_cases.length === 0" style="font-size: 12.5px; color: var(--muted)">
              暂无从 FAIL 转 PASS 的题目
            </div>
            <div v-for="c in diffReport.fixed_cases" :key="c.case_id" class="case-item">
              <strong>{{ c.case_id }}</strong> · {{ c.description }}
              <div style="font-size: 12px; color: var(--muted); margin-top: 4px">
                原失败标签: {{ taxonomyLabels[c.prev_failure_tag] || c.prev_failure_tag }}
              </div>
            </div>
          </div>

          <div class="diff-col" style="border-top: 3px solid var(--red)">
            <h3 style="margin: 0 0 10px; font-size: 14px; color: var(--red)">
              Regressed 退化阻断项 ({{ diffReport.regressed_count }})
            </h3>
            <div v-if="diffReport.regressed_cases.length === 0" style="font-size: 12.5px; color: var(--green)">
              零退化（未破坏任何原通过用例）
            </div>
            <div v-for="c in diffReport.regressed_cases" :key="c.case_id" class="case-item">
              <strong>{{ c.case_id }}</strong> · {{ c.description }}
              <div style="font-size: 12px; color: var(--red); margin-top: 4px">
                新失败根因: {{ taxonomyLabels[c.new_failure_tag] || c.new_failure_tag }}
              </div>
            </div>
          </div>

          <div class="diff-col" style="border-top: 3px solid var(--amber)">
            <h3 style="margin: 0 0 10px; font-size: 14px; color: var(--amber)">
              Persistent 持续待攻克项 ({{ diffReport.persistent_fail_count }})
            </h3>
            <div v-if="diffReport.persistent_failed_cases.length === 0" style="font-size: 12.5px; color: var(--muted)">
              无持续失败项
            </div>
            <div v-for="c in diffReport.persistent_failed_cases" :key="c.case_id" class="case-item">
              <strong>{{ c.case_id }}</strong> · {{ c.description }}
              <div style="font-size: 12px; color: var(--muted); margin-top: 4px">
                根因: {{ taxonomyLabels[c.new_failure_tag] || c.new_failure_tag }}
              </div>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- Tab 3: Case Inspector & Sandbox Replay -->
    <section v-if="activeTab === 'inspector'" class="panel-card">
      <div class="panel-head">
        <h2 class="panel-title">失败根因自动归因 & 单题沙盒实时重放</h2>
        <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
          <select v-model="selectedRunId" class="select-input" @change="loadRunDetail(selectedRunId)">
            <option v-for="r in runs" :key="r.run_id" :value="r.run_id">
              批次 {{ r.run_id }} ({{ r.dataset_version }} · {{ r.pass_rate }}%)
            </option>
          </select>
          <label style="font-size: 13px; display: flex; align-items: center; gap: 4px; cursor: pointer">
            <input v-model="filterOnlyFailed" type="checkbox" />
            仅看失败题
          </label>
          <select v-model="filterTag" class="select-input">
            <option value="">全部根因标签</option>
            <option v-for="(label, tag) in taxonomyLabels" :key="tag" :value="tag">
              {{ label }} ({{ tag }})
            </option>
          </select>
        </div>
      </div>

      <div v-for="c in filteredCases" :key="c.case_id" class="case-item">
        <div style="display: flex; justify-content: space-between; align-items: center; gap: 12px">
          <div>
            <span class="badge" :class="c.passed ? 'badge-pass' : 'badge-fail'">
              {{ c.passed ? "PASS" : "FAIL" }}
            </span>
            <strong class="mono" style="margin-left: 8px">{{ c.case_id }}</strong>
            <span class="badge badge-neutral" style="margin-left: 6px">{{ c.category }}</span>
            <span v-if="c.failure_tag" class="badge badge-warn" style="margin-left: 6px">
              根因: {{ c.failure_label }}
            </span>
            <span v-if="c.cache_hit" class="badge badge-pass" style="margin-left: 6px">Semantic Cache 命中</span>
            <span style="margin-left: 10px; font-size: 13.5px">{{ c.description }} — 「{{ c.query }}」</span>
          </div>
          <div style="display: flex; gap: 8px; flex-shrink: 0">
            <button
              class="btn"
              style="padding: 4px 10px; font-size: 12px"
              @click="expandedCaseId = expandedCaseId === c.case_id ? null : c.case_id"
            >
              {{ expandedCaseId === c.case_id ? "收起轨迹" : "展开轨迹" }}
            </button>
            <button
              class="btn btn-primary"
              style="padding: 4px 10px; font-size: 12px"
              :disabled="replayingId === c.case_id"
              @click="replayCase(c.case_id)"
            >
              {{ replayingId === c.case_id ? "重放中…" : "▶ 单题重放" }}
            </button>
          </div>
        </div>

        <div v-if="c.reasons.length > 0" style="margin-top: 6px; font-size: 12px; color: var(--red)">
          诊断原因：{{ c.reasons.join(" | ") }}
        </div>

        <div v-if="expandedCaseId === c.case_id" class="case-detail-box">
          <div><strong>实际路由：</strong>{{ c.actual.route || "-" }} ｜ <strong>调用工具：</strong>{{ (c.actual.tools_called || []).join(" → ") || "无" }} ｜ <strong>耗时：</strong>{{ c.elapsed_s }}s</div>
          <div v-if="c.judge" style="margin-top: 4px">
            <strong>LLM-as-Judge 判词：</strong>faithful={{ c.judge.faithful }}, hallucinated={{ c.judge.hallucinated }} ({{ c.judge.reason }})
          </div>
          <div style="margin-top: 6px"><strong>模型回复：</strong>{{ c.actual.content }}</div>

          <div
            v-if="replayResult[c.case_id]"
            style="margin-top: 10px; padding-top: 10px; border-top: 1px dashed #cbd5e1"
          >
            <strong style="color: var(--primary)">
              [最新实时沙盒重放结果] {{ replayResult[c.case_id].passed ? "PASS ✅" : "FAIL ❌" }}
              ({{ replayResult[c.case_id].elapsed_s }}s · cache_hit={{ replayResult[c.case_id].cache_hit }})
            </strong>
            <div>最新路由: {{ replayResult[c.case_id].actual.route }} | 工具: {{ (replayResult[c.case_id].actual.tools_called || []).join(" → ") || "无" }}</div>
            <div>最新回复: {{ replayResult[c.case_id].actual.content }}</div>
          </div>
        </div>
      </div>
    </section>

    <!-- Tab 4: Online Badcase Flywheel -->
    <section v-if="activeTab === 'badcases'" class="panel-card">
      <div class="panel-head">
        <h2 class="panel-title">线上异常会话回流池 → 一键转正金标集</h2>
      </div>

      <div style="display: flex; gap: 10px; margin-bottom: 16px; flex-wrap: wrap">
        <input
          v-model="newFlagQuery"
          class="text-input"
          style="flex: 1; min-width: 260px"
          placeholder="手动模拟录入一条线上疑难提问（如：积分换购的商品退货后积分怎么退？）"
        />
        <input
          v-model="newFlagReply"
          class="text-input"
          style="flex: 1; min-width: 220px"
          placeholder="当时的缺陷回复或备注（可选）"
        />
        <button class="btn btn-primary" @click="submitManualBadcase">+ 录入候选池</button>
      </div>

      <div v-if="badcases.length === 0" style="font-size: 13px; color: var(--muted); padding: 12px 0">
        当前暂无线上异常 Badcase（当线上出现规则降级、工具异常、响应 ≥8s 或手动打标时会自动汇入此处）。
      </div>

      <div v-for="b in badcases" :key="b.id" class="case-item">
        <div style="display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap">
          <div>
            <span
              class="badge"
              :class="b.status === 'PROMOTED' ? 'badge-pass' : b.status === 'IGNORED' ? 'badge-neutral' : 'badge-warn'"
            >
              {{ b.status }}
            </span>
            <span class="badge badge-neutral" style="margin-left: 6px">触发原因: {{ b.capture_reason }}</span>
            <span
              class="badge"
              :class="b.hit_count > 1 ? 'badge-fail' : 'badge-neutral'"
              style="margin-left: 6px"
            >
              影响次数 ×{{ b.hit_count || 1 }}
            </span>
            <span class="mono" style="margin-left: 8px; font-size: 12px; color: var(--muted)">
              session={{ b.session_id }}
            </span>
            <strong style="margin-left: 10px">「{{ b.user_query }}」</strong>
          </div>
          <span v-if="b.promoted_case_id" class="badge badge-pass">
            已转正为 {{ b.promoted_case_id }}
          </span>
        </div>

        <div v-if="b.assistant_reply" style="margin-top: 6px; font-size: 12.5px; color: var(--muted)">
          原回复摘要：{{ b.assistant_reply.slice(0, 160) }}
        </div>

        <div
          v-if="b.status === 'PENDING'"
          style="margin-top: 10px; display: flex; gap: 8px; align-items: center; flex-wrap: wrap"
        >
          <select v-model="promoteRoute[b.id]" class="select-input">
            <option value="">期望路由 (默认 product_qa)</option>
            <option value="product_qa">product_qa (规则/知识问答)</option>
            <option value="guide">guide (导购选品)</option>
            <option value="order_aftersale">order_aftersale (订单售后)</option>
            <option value="handoff">handoff (转人工)</option>
          </select>
          <input
            v-model="promoteKeywords[b.id]"
            class="text-input"
            style="min-width: 240px"
            placeholder="期望必含关键词，逗号分隔（如：清零,比例）"
          />
          <button
            class="btn"
            :disabled="draftingId === b.id"
            @click="generateAiDraft(b)"
          >
            {{ draftingId === b.id ? "生成中…" : "✨ AI 预填草稿" }}
          </button>
          <button class="btn btn-primary" @click="promoteItem(b)">✓ 转正入 v2 金标集</button>
          <button class="btn" @click="ignoreItem(b.id)">忽略</button>
        </div>
      </div>
    </section>
  </div>
</template>
