<template>
  <div>
    <transition name="fade">
      <div v-if="toast.message" class="toast-banner" :class="toast.type">{{ toast.message }}</div>
    </transition>

    <div class="page-header">
      <div>
        <h1>系统审计</h1>
        <p class="page-desc">
          把「谁点了什么按钮」的流水账，变成「哪几件事值得看一眼」。检出归规则，模型只负责补盲区和写说明。
        </p>
      </div>
    </div>

    <!-- ============ 扫描 ============ -->
    <div class="panel scan-panel">
      <div class="panel-header">
        <h2 class="panel-title">扫描</h2>
        <div class="scan-actions">
          <select v-model.number="days" :disabled="scanning">
            <option :value="1">近 1 天</option>
            <option :value="3">近 3 天</option>
            <option :value="7">近 7 天</option>
            <option :value="14">近 14 天</option>
            <option :value="30">近 30 天</option>
            <!-- 90 天是后端上限；历史日志可能远在几十天前，不给这个选项
                 页面上就会一直显示「0 条日志 · 未发现异常」 -->
            <option :value="90">近 90 天</option>
          </select>
          <label class="scan-toggle">
            <input v-model="useLlmChecked" type="checkbox" :disabled="scanning" />
            允许模型参与
          </label>
          <button class="btn btn-primary" type="button" :disabled="scanning" @click="runScan">
            {{ scanning ? '扫描中…' : '开始扫描' }}
          </button>
        </div>
      </div>
      <div class="panel-body">
        <p class="field-hint">
          扫描是同步的：点完要等它跑完。只跑规则约 0.5 秒；开了模型说明，本地 7B 可能要几分钟，云端十几秒。
          不想等就把「启用模型说明」取消勾选 —— <strong>检出结果完全一样</strong>，区别只在说明写得好不好。
        </p>
        <div v-if="scanning" class="scan-progress">
          <div class="scan-progress-bar"></div>
          <span>已等待 {{ scanSeconds }} 秒{{ model.local ? '，本地模型较慢，请勿关闭页面' : '' }}</span>
        </div>
      </div>
    </div>

    <!-- ============ 概览 ============ -->
    <div class="stat-grid" v-if="summary">
      <div class="stat-card">
        <span class="stat-label">待处理</span>
        <strong class="stat-value" :class="{ danger: summary.open_total > 0 }">{{ summary.open_total }}</strong>
        <span class="stat-sub">近 {{ summary.days }} 天未确认</span>
      </div>
      <div class="stat-card">
        <span class="stat-label">高危</span>
        <strong class="stat-value" :class="{ danger: summary.by_severity.HIGH > 0 }">{{ summary.by_severity.HIGH }}</strong>
        <span class="stat-sub">中危 {{ summary.by_severity.MEDIUM }} · 低危 {{ summary.by_severity.LOW }}</span>
      </div>
      <div class="stat-card">
        <span class="stat-label">最近一次扫描</span>
        <strong class="stat-value small">{{ lastRunLabel }}</strong>
        <span class="stat-sub">{{ lastRunSub }}</span>
      </div>
      <div class="stat-card">
        <span class="stat-label">模型</span>
        <strong class="stat-value small">{{ modelLabel }}</strong>
        <span class="stat-sub">{{ model.enabled ? '仅用于补盲区与写说明' : '未启用，全部走规则与模板' }}</span>
      </div>
    </div>

    <!-- ============ 本次结论 ============ -->
    <div v-if="current" class="panel">
      <div class="panel-header">
        <h2 class="panel-title">扫描结果</h2>
        <span class="run-meta">
          {{ fmtWindow(current.summary.window) }} · 读了 {{ current.summary.rows_read }} 行 ·
          {{ current.summary.event_count }} 个事件 · 用时 {{ elapsedOf(current.steps) }} 秒
        </span>
      </div>
      <div class="panel-body">
        <div class="headline" :class="current.summary.finding_count ? 'warn' : 'ok'">
          {{ current.summary.headline }}
        </div>

        <!-- 覆盖度：报告必须自己说清少看了什么 -->
        <div v-if="!current.summary.complete" class="coverage-box">
          <strong>这份结论不完整</strong>
          <ul>
            <li v-if="current.summary.coverage.rows_unparsed">
              {{ current.summary.coverage.rows_unparsed }} 条日志无法识别动作，没有参与判定
            </li>
            <li v-if="current.summary.coverage.rows_fallback">
              {{ current.summary.coverage.rows_fallback }} 条是从历史中文内容反推的对象（历史行没有结构化列）
            </li>
            <li v-if="current.summary.coverage.account_states_missing">
              {{ current.summary.coverage.account_states_missing }} 个操作人查不到账号档案，相关规则已跳过
            </li>
            <li v-for="(note, i) in current.summary.coverage.notes || []" :key="i">{{ note }}</li>
          </ul>
        </div>
      </div>
    </div>

    <!-- ============ 发现 ============ -->
    <div v-if="findings.length" class="finding-list">
      <div v-for="item in findings" :key="item.id" class="finding" :class="severityKey(item.severity)">
        <div class="finding-head">
          <span class="badge" :class="severityBadge(item.severity)">{{ severityLabel(item.severity) }}</span>
          <strong class="finding-title">{{ item.title }}</strong>
          <span class="finding-rule">{{ ruleName(item.rule_id) }}</span>
          <span class="finding-subject">{{ subjectLabel(item.subject) }}</span>
        </div>

        <p class="finding-detail">{{ item.detail }}</p>

        <div v-if="item.evidence && item.evidence.length" class="finding-evidence">
          <button class="link-btn" type="button" @click="toggleEvidence(item.id)">
            {{ opened[item.id] ? '收起证据' : `展开证据（${item.evidence.length} 条日志）` }}
          </button>
          <div v-if="opened[item.id]" class="data-table-wrap">
            <table class="data-table">
              <thead>
                <tr>
                  <th>时间</th>
                  <th>操作人</th>
                  <th>动作</th>
                  <th>对象</th>
                  <th>结果</th>
                  <th>原文</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in item.evidence" :key="row.log_id">
                  <td class="nowrap">{{ row.at }}</td>
                  <td>{{ row.actor }}<span class="muted">（{{ row.role }}）</span></td>
                  <td>{{ actionLabel(row.action) }}</td>
                  <td>{{ row.target || '-' }}</td>
                  <td><span class="badge" :class="resultBadge(row.result)">{{ resultLabel(row.result) }}</span></td>
                  <td class="evidence-text">
                    日志 #{{ row.log_id }} {{ row.content }}
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <p v-if="item.suggestion" class="finding-suggestion">建议：{{ item.suggestion }}</p>

        <div class="finding-actions">
          <template v-if="dismissingId === item.id">
            <input
              v-model="dismissReason"
              class="dismiss-input"
              type="text"
              maxlength="200"
              placeholder="为什么是正常操作？（选填，会记进明细）"
              @keyup.enter="confirmDismiss(item)"
            />
            <button class="btn btn-primary" type="button" @click="confirmDismiss(item)">确认</button>
            <button class="btn" type="button" @click="dismissingId = null">取消</button>
          </template>
          <button v-else class="btn" type="button" @click="startDismiss(item)">确认误报</button>
          <span class="muted small">确认后 30 天内不再重复提示；审计不做任何处置。</span>
        </div>
      </div>
    </div>

    <div v-else-if="current" class="empty-state">
      这个窗口里没有需要确认的问题。
      <span v-if="!current.summary.complete" class="muted">
        但上面的覆盖度显示有日志没读到，别把「没发现」当成「没问题」。
      </span>
    </div>

    <!-- ============ 依据：日志量与规则 ============ -->
    <!-- v-if 必须有：概览还没回来时 summary 是 null，
         模板里直接读 summary.log_volume 会在首屏报错整页白掉 -->
    <div v-if="summary" class="split-layout">
      <div class="panel">
        <div class="panel-header">
          <h2 class="panel-title">每天日志量</h2>
          <span class="run-meta">用来判断上面那些结论能不能信</span>
        </div>
        <div class="panel-body">
          <p class="field-hint">
            某天一条日志都没有，那天的「未发现异常」只能说明中间件没在跑。
          </p>
          <div v-if="!summary.log_volume.length" class="muted">
            这段时间一条日志都没有 —— 不是「没问题」，而是没有数据可判。
            把上面的回溯天数调大一点试试。
          </div>
          <div v-for="row in summary.log_volume" :key="row.day" class="vol-row">
            <span class="vol-day">{{ row.day.slice(5) }}</span>
            <div class="vol-track">
              <div class="vol-bar" :class="{ empty: row.total === 0 }" :style="{ width: volWidth(row) }"></div>
            </div>
            <span class="vol-num">
              {{ row.total }} 条
              <span v-if="row.total === 0" class="danger">没有日志</span>
              <span v-else-if="row.not_ok" class="muted">（{{ row.not_ok }} 条非成功）</span>
            </span>
          </div>
        </div>
      </div>

      <div class="panel">
        <div class="panel-header">
          <h2 class="panel-title">判定规则</h2>
          <span class="run-meta">由接口下发，前端不另写一份</span>
        </div>
        <div class="panel-body no-padding">
          <div class="data-table-wrap">
            <table class="data-table">
              <thead>
                <tr>
                  <th>规则</th>
                  <th>严重度</th>
                  <th>说明</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="rule in summary.rules" :key="rule.rule_id">
                  <td>{{ rule.name }}</td>
                  <td><span class="badge" :class="severityBadge(rule.severity)">{{ severityLabel(rule.severity) }}</span></td>
                  <td class="rule-desc">{{ rule.description }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </div>

    <!-- ============ 执行记录 ============ -->
    <div v-if="current && current.steps && current.steps.length" class="panel">
      <div class="panel-header">
        <h2 class="panel-title">这次扫描做了什么</h2>
        <span class="run-meta">每一步的耗时与模型用量</span>
      </div>
      <div class="panel-body no-padding">
        <div class="data-table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>步骤</th>
                <th>状态</th>
                <th>耗时</th>
                <th>模型</th>
                <th>token</th>
                <th>备注</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(step, i) in current.steps" :key="i">
                <td>{{ stepLabel(step.agent) }}</td>
                <td>
                  <span class="badge" :class="step.status === 'OK' ? 'success' : 'danger'">
                    {{ step.status === 'OK' ? '正常' : '降级' }}
                  </span>
                </td>
                <td>{{ step.ms }} ms</td>
                <td class="muted">{{ step.model || '-' }}</td>
                <td class="muted">
                  {{ step.tokens_in || step.tokens_out ? `${step.tokens_in || 0} / ${step.tokens_out || 0}` : '-' }}
                </td>
                <td class="muted small">{{ step.note || step.error || '-' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, reactive, ref } from "vue";
import { useToast } from "../composables/useToast";
import {
  dismissAuditFinding,
  getAuditRun,
  getAuditSummary,
  runAuditScan
} from "../api/audit";

const toast = useToast();

const days = ref(7);
// 三态：null = 不传，由后端 AUDIT_LLM_ENABLED 决定；false = 明确只跑规则。
// 前端不硬塞 true —— 否则运维在 .env 里关掉模型也能被页面重新打开。
const useLlm = ref(null);
const useLlmChecked = computed({
  get: () => useLlm.value !== false,
  set: (checked) => {
    useLlm.value = checked ? null : false;
  }
});
const scanning = ref(false);
const scanSeconds = ref(0);
let scanTimer = null;

const summary = ref(null);
// 当前展示的那次扫描结果（结构统一成 { summary, findings, steps }）
const current = ref(null);
const findings = ref([]);

const opened = reactive({});
const dismissingId = ref(null);
const dismissReason = ref("");

const model = computed(() => (summary.value && summary.value.model) || {});

const modelLabel = computed(() => {
  const info = model.value;
  if (!info.enabled) return "未启用";
  const where = info.local ? "本地" : info.provider_label || info.provider;
  return `${where} · ${info.model}`;
});

const lastRunLabel = computed(() => {
  const run = summary.value && summary.value.latest_run;
  if (!run) return "从未扫描";
  return {
    SUCCEEDED: "成功",
    DEGRADED: "部分完成",
    FAILED: "失败",
    RUNNING: "进行中",
    NEEDS_REVIEW: "待确认"
  }[run.status] || run.status;
});

const lastRunSub = computed(() => {
  const run = summary.value && summary.value.latest_run;
  if (!run) return "点上面的「开始扫描」跑一次";
  return `${fmtTime(run.created_at)} · 发现 ${run.finding_count} 条`;
});

function fmtTime(value) {
  if (!value) return "-";
  return String(value).replace("T", " ").slice(0, 16);
}

function fmtWindow(win) {
  if (!win) return "-";
  return `${win.start} ~ ${win.end}`;
}

function elapsedOf(steps) {
  const total = (steps || []).reduce((sum, step) => sum + (step.ms || 0), 0);
  return (total / 1000).toFixed(1);
}

function severityLabel(severity) {
  return { HIGH: "高危", MEDIUM: "中危", LOW: "低危" }[severity] || severity;
}

function severityBadge(severity) {
  return { HIGH: "danger", MEDIUM: "warn", LOW: "info" }[severity] || "muted";
}

function severityKey(severity) {
  return "sev-" + String(severity || "").toLowerCase();
}

function resultLabel(result) {
  return {
    success: "成功",
    denied: "被拒绝",
    failed: "失败",
    error: "出错"
  }[result] || result || "-";
}

function resultBadge(result) {
  return {
    success: "success",
    denied: "danger",
    failed: "warn",
    error: "danger"
  }[result] || "muted";
}

/** 动作码转中文；未收录的原样显示，不猜 */
function actionLabel(action) {
  return {
    create: "新增",
    update: "修改",
    delete: "删除",
    login: "登录",
    login_fail: "登录失败",
    checkin: "签到",
    config: "配置变更",
    export: "导出",
    other: "未识别"
  }[action] || action || "-";
}

function stepLabel(agent) {
  return {
    events: "① 事件归一",
    reconstructor: "② 补全（Agent）",
    correlator: "③ 批次归并",
    rules: "④ 规则判定",
    investigator: "⑤ 取证（Agent）",
    explainer: "⑥ 写说明（Agent）",
    pipeline: "⑦ 落库与报告"
  }[agent] || agent;
}

/** 规则中文名只从接口下发的那份里取，编辑层不另维护一份 */
function ruleName(ruleId) {
  const rules = (summary.value && summary.value.rules) || [];
  const hit = rules.find((rule) => rule.rule_id === ruleId);
  return hit ? hit.name : ruleId;
}

function toggleEvidence(id) {
  opened[id] = !opened[id];
}

/**
 * 操作人显示。
 *
 * 历史日志里 `user` 字段存过纯数字（早期测试数据直接写了时间戳），
 * 原样显示出来就是「[1700424000]」，看的人只会以为是页面坏了。
 * 这里只做展示层的兜底，不改数据 —— 真实姓名的归一由还原 Agent 负责。
 */
function subjectLabel(value) {
  const text = String(value || "").trim();
  if (!text) return "未知操作人";
  if (/^\d{6,}$/.test(text)) return `用户 #${text}`;
  return text;
}

function volWidth(row) {
  const volume = (summary.value && summary.value.log_volume) || [];
  const max = Math.max(...volume.map((item) => item.total), 1);
  if (row.total === 0) return "2px";
  return Math.max(4, Math.round((row.total / max) * 100)) + "%";
}

async function loadSummary() {
  const res = await getAuditSummary(days.value);
  summary.value = res.data;
  return res.data;
}

async function loadRun(runId) {
  const res = await getAuditRun(runId);
  const data = res.data;
  current.value = {
    summary: {
      window: {
        start: fmtTime(data.window_start),
        end: fmtTime(data.window_end)
      },
      headline: data.headline || "",
      rows_read: (data.coverage && data.coverage.rows_read) || 0,
      event_count: data.event_count || 0,
      finding_count: data.finding_count || 0,
      coverage: data.coverage || {},
      complete: data.complete !== false
    },
    findings: data.findings || [],
    steps: data.steps || []
  };
  findings.value = data.findings || [];
  return data;
}

async function runScan() {
  if (scanning.value) return;
  scanning.value = true;
  scanSeconds.value = 0;
  scanTimer = window.setInterval(() => {
    scanSeconds.value += 1;
  }, 1000);

  try {
    const res = await runAuditScan({ days: days.value, use_llm: useLlm.value });
    const data = res.data;
    current.value = {
      summary: data.summary,
      findings: data.findings || [],
      steps: data.steps || []
    };
    findings.value = data.findings || [];
    Object.keys(opened).forEach((key) => delete opened[key]);
    await loadSummary();
    toast.show(data.summary.finding_count
      ? `扫描完成，发现 ${data.summary.finding_count} 条待确认`
      : "扫描完成，未发现异常");
  } catch (error) {
    toast.show(error.message || "扫描失败", "error");
  } finally {
    window.clearInterval(scanTimer);
    scanning.value = false;
  }
}

function startDismiss(item) {
  dismissingId.value = item.id;
  dismissReason.value = "";
}

async function confirmDismiss(item) {
  try {
    await dismissAuditFinding(item.id, dismissReason.value.trim());
    findings.value = findings.value.filter((row) => row.id !== item.id);
    if (current.value) {
      current.value.findings = findings.value;
    }
    dismissingId.value = null;
    dismissReason.value = "";
    toast.show("已确认，30 天内不再提示");
    await loadSummary();
  } catch (error) {
    toast.show(error.message || "操作失败", "error");
  }
}

onMounted(async () => {
  try {
    const data = await loadSummary();
    // 进来先展示上一次的结果，省得每次都要重新扫一遍
    if (data.latest_run && data.latest_run.run_id) {
      await loadRun(data.latest_run.run_id);
    }
  } catch (error) {
    toast.show(error.message || "加载审计概览失败", "error");
  }
});

onUnmounted(() => {
  window.clearInterval(scanTimer);
});
</script>

<style scoped>
.page-header {
  margin-bottom: 16px;
}

.scan-panel {
  margin-bottom: 16px;
}

.scan-actions {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 12px;
}

.scan-actions select {
  padding: 6px 10px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--surface);
  color: var(--text);
}

.scan-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  color: var(--muted);
}

.scan-progress {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-top: 12px;
  font-size: 13px;
  color: var(--muted);
}

.scan-progress-bar {
  flex: 1;
  height: 6px;
  border-radius: 3px;
  background: linear-gradient(90deg, var(--primary-light), var(--primary), var(--primary-light));
  background-size: 200% 100%;
  animation: slide 1.4s linear infinite;
}

@keyframes slide {
  from { background-position: 0 0; }
  to { background-position: -200% 0; }
}

.stat-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 12px;
  margin-bottom: 16px;
}

.stat-card {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 14px 16px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  box-shadow: var(--shadow);
}

.stat-label {
  font-size: 12px;
  color: var(--muted);
}

.stat-value {
  font-size: 24px;
  line-height: 1.2;
  color: var(--text);
}

.stat-value.small {
  font-size: 15px;
}

.stat-value.danger {
  color: var(--danger);
}

.stat-sub {
  font-size: 12px;
  color: var(--muted);
}

.headline {
  padding: 12px 14px;
  border-radius: var(--radius);
  font-size: 15px;
  line-height: 1.6;
}

.headline.ok {
  background: #ecfdf5;
  color: #065f46;
}

.headline.warn {
  background: #fff7ed;
  color: #9a3412;
}

.coverage-box {
  margin-top: 12px;
  padding: 12px 14px;
  border-left: 3px solid var(--accent);
  background: var(--surface-soft);
  border-radius: var(--radius);
  font-size: 13px;
  color: var(--text);
}

.coverage-box ul {
  margin: 6px 0 0;
  padding-left: 18px;
}

.run-meta {
  margin-left: auto;
  font-size: 12px;
  color: var(--muted);
}

.finding-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
  margin-bottom: 16px;
}

.finding {
  background: var(--surface);
  border: 1px solid var(--border);
  border-left: 4px solid var(--muted);
  border-radius: var(--radius);
  padding: 14px 16px;
  box-shadow: var(--shadow);
}

.finding.sev-high {
  border-left-color: var(--danger);
}

.finding.sev-medium {
  border-left-color: var(--accent);
}

.finding.sev-low {
  border-left-color: var(--primary);
}

.finding-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.finding-title {
  font-size: 15px;
  color: var(--text);
}

.finding-rule {
  font-size: 12px;
  color: var(--muted);
  padding: 1px 6px;
  border: 1px solid var(--border);
  border-radius: 10px;
}

.finding-subject {
  font-size: 12px;
  color: var(--muted);
  margin-left: auto;
}

.finding-detail {
  margin: 10px 0 0;
  font-size: 13px;
  line-height: 1.75;
  color: var(--text);
  white-space: pre-wrap;
}

.finding-suggestion {
  margin: 8px 0 0;
  font-size: 13px;
  color: var(--primary-dark);
}

.finding-evidence {
  margin-top: 10px;
}

.link-btn {
  background: none;
  border: none;
  padding: 0;
  color: var(--primary);
  font-size: 13px;
  cursor: pointer;
  text-decoration: underline;
}

.finding-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 12px;
  flex-wrap: wrap;
}

.dismiss-input {
  flex: 1;
  min-width: 220px;
  padding: 6px 10px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  font-size: 13px;
}

.evidence-text {
  max-width: 420px;
  font-size: 12px;
  color: var(--muted);
  word-break: break-all;
}

.rule-desc {
  font-size: 12px;
  color: var(--muted);
}

.nowrap {
  white-space: nowrap;
}

.muted {
  color: var(--muted);
}

.small {
  font-size: 12px;
}

.danger {
  color: var(--danger);
}

.empty-state {
  padding: 24px;
  margin-bottom: 16px;
  background: var(--surface);
  border: 1px dashed var(--border);
  border-radius: var(--radius);
  color: var(--muted);
  text-align: center;
}

.vol-row {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 8px;
  font-size: 13px;
}

.vol-day {
  width: 42px;
  color: var(--muted);
  flex: none;
}

.vol-track {
  flex: 1;
  height: 14px;
  background: var(--surface-soft);
  border-radius: 7px;
  overflow: hidden;
}

.vol-bar {
  height: 100%;
  background: var(--primary);
  border-radius: 7px;
}

.vol-bar.empty {
  background: var(--danger);
}

.vol-num {
  width: 130px;
  flex: none;
  text-align: right;
  color: var(--text);
}
</style>
