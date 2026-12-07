import request from './request.js'

/**
 * 审计接口。前缀 /system/audit，后端只放行超级管理员。
 *
 * 注意扫描接口是**同步**的：后端会一直等到规则跑完（带模型时还可能等三个
 * Agent 走完，本地 7B 一条说明十几秒）。request.js 的全局超时是 10 秒，
 * 这里必须单独放开，否则页面会在模型还在推理时先报「请求超时」。
 */
const SCAN_TIMEOUT = 10 * 60 * 1000

export function getAuditSummary(days = 7) {
    return request({
        url: '/system/audit/summary',
        method: 'get',
        params: { days }
    })
}

export function runAuditScan(data = {}) {
    return request({
        url: '/system/audit/scan',
        method: 'post',
        timeout: SCAN_TIMEOUT,
        data: {
            days: data.days,
            // 不传 = 跟随 AUDIT_LLM_ENABLED；传 false = 只跑确定性链路
            use_llm: data.use_llm
        }
    })
}

export function getAuditRun(runId, includeDismissed = false) {
    return request({
        url: `/system/audit/runs/${runId}`,
        method: 'get',
        params: { include_dismissed: includeDismissed }
    })
}

export function dismissAuditFinding(findingId, reason) {
    return request({
        url: `/system/audit/findings/${findingId}/dismiss`,
        method: 'post',
        data: { reason: reason || null }
    })
}
