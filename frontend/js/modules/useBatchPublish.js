/**
 * useBatchPublish.js - 历史页批量发布：确认清单 + 严格串行队列
 *
 * 契约见 docs/publish-batch-plan.md 4.3：
 * - 按勾选顺序逐条发布，上一条到终态（submitted / published / failed / cancelled）
 *   才发下一条，严禁并发提交；
 * - 请求体取 GET /api/publish/draft/{task_id} 的合并草稿（已保存草稿 > _publish.json）；
 * - video.exists === false → skipped「无成品视频」；
 * - POST /api/publish/submit 409 → skipped（已投稿过 / 后端原话）；
 * - 停止只拦后续条目，不中断当前这条（当前条要取消请到处理中心点取消）。
 */
const { ref, reactive, computed } = window.Vue;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const POLL_INTERVAL_MS = 2000;
const POLL_MAX_ERRORS = 5;

const deriveTitle = (draft) => {
    if (!draft || typeof draft !== 'object') return '';
    if (typeof draft.title === 'string' && draft.title.trim()) return draft.title.trim();
    if (Array.isArray(draft.titles) && typeof draft.titles[0] === 'string') {
        return draft.titles[0].trim();
    }
    return '';
};

export function useBatchPublish() {
    const batchPublishConfirmVisible = ref(false);
    const batchPublishConfirmItems = ref([]);   // [{task_id, filename, title, timing}]
    const batchPublishMaxConcurrent = ref(1);   // 仅读取展示；>1 暂不生效（固定串行）

    const batchPublishRunning = ref(false);
    const batchPublishTotal = ref(0);
    const batchPublishCurrent = ref(0);         // 当前序号（1-based）
    const batchPublishCurrentName = ref('');
    const batchPublishItems = ref([]);          // [{task_id, filename, status, reason, bvid}]

    const batchPublishSummaryVisible = ref(false);
    const batchPublishSummary = reactive({ success: 0, failed: 0, skipped: 0, problems: [] });

    let batchPublishQueue = [];
    let stopRequested = false;

    const batchPublishStatusText = computed(() => {
        if (!batchPublishRunning.value) return '';
        return '正在发布 ' + batchPublishCurrent.value + '/' + batchPublishTotal.value
            + (batchPublishCurrentName.value ? ' · ' + batchPublishCurrentName.value : '');
    });

    // 只读取展示并发口子：>1 暂不生效，本模块始终严格串行
    const readMaxConcurrent = async () => {
        try {
            const res = await fetch('/api/config');
            if (!res.ok) return;
            const data = await res.json();
            const raw = data && data.bili ? Number(data.bili.max_concurrent) : NaN;
            batchPublishMaxConcurrent.value = Number.isFinite(raw) && raw >= 1 ? Math.floor(raw) : 1;
        } catch (e) {
            // 读不到就按默认 1 展示，不影响发布
        }
    };

    const fetchDraftPreview = async (item) => {
        try {
            const res = await fetch('/api/publish/draft/' + encodeURIComponent(item.task_id));
            const data = await res.json().catch(() => ({}));
            if (!res.ok) {
                return {
                    task_id: item.task_id,
                    filename: item.filename,
                    title: '（读取草稿失败：' + (data.detail || ('HTTP ' + res.status)) + '）',
                    timing: ''
                };
            }
            const draft = data.draft || {};
            return {
                task_id: item.task_id,
                filename: item.filename,
                title: deriveTitle(draft) || '（无标题）',
                timing: typeof draft.timing === 'string' ? draft.timing.trim() : ''
            };
        } catch (e) {
            return {
                task_id: item.task_id,
                filename: item.filename,
                title: '（读取草稿失败：' + e.message + '）',
                timing: ''
            };
        }
    };

    // 点「📤 批量发布」：非 success 的提示并跳过，success 的逐条取草稿做确认清单
    const prepareBatchPublish = async (selectedIds, tasks) => {
        if (batchPublishRunning.value) {
            window.ElementPlus.ElMessage.warning('批量发布正在进行中');
            return;
        }
        const byId = new Map((tasks || []).map(t => [t.task_id, t]));
        const picked = (selectedIds || []).map(id => byId.get(id)).filter(Boolean);
        const successTasks = picked.filter(t => t.status === 'success');
        const skippedTasks = picked.filter(t => t.status !== 'success');

        if (skippedTasks.length > 0) {
            const names = skippedTasks.map(t => t.original_filename || t.task_id).join('、');
            window.ElementPlus.ElMessage.warning(
                '已跳过 ' + skippedTasks.length + ' 个非成功状态任务：' + names);
        }
        if (successTasks.length === 0) {
            window.ElementPlus.ElMessage.warning('勾选的任务里没有状态为「成功」的任务');
            return;
        }

        const queue = successTasks.map(t => ({
            task_id: t.task_id,
            filename: t.original_filename || t.task_id
        }));
        batchPublishQueue = queue;
        const [previews] = await Promise.all([
            Promise.all(queue.map(item => fetchDraftPreview(item))),
            readMaxConcurrent()
        ]);
        batchPublishConfirmItems.value = previews;
        batchPublishConfirmVisible.value = true;
    };

    const pollPublishRecord = async (publishId) => {
        let errorCount = 0;
        while (true) {
            await sleep(POLL_INTERVAL_MS);
            try {
                const res = await fetch('/api/publish/' + encodeURIComponent(publishId));
                if (res.status === 404) {
                    return { status: 'failed', reason: '发布记录不存在' };
                }
                if (!res.ok) {
                    errorCount += 1;
                    if (errorCount >= POLL_MAX_ERRORS) {
                        return { status: 'failed', reason: '查询发布进度失败（HTTP ' + res.status + '）' };
                    }
                    continue;
                }
                errorCount = 0;
                const data = await res.json();
                if (data.status === 'submitted' || data.status === 'published') {
                    return { status: 'success', bvid: data.bvid || '' };
                }
                if (data.status === 'failed') {
                    return { status: 'failed', reason: data.error_message || '投稿失败' };
                }
                if (data.status === 'cancelled') {
                    return { status: 'failed', reason: '已取消' };
                }
                // uploading / submitting：继续等
            } catch (e) {
                errorCount += 1;
                if (errorCount >= POLL_MAX_ERRORS) {
                    return { status: 'failed', reason: '查询发布进度失败：' + e.message };
                }
            }
        }
    };

    const runOne = async (item) => {
        // a. 取合并后的草稿
        let draftData;
        try {
            const res = await fetch('/api/publish/draft/' + encodeURIComponent(item.task_id));
            const data = await res.json().catch(() => ({}));
            if (!res.ok) {
                return { status: 'failed', reason: '读取草稿失败：' + (data.detail || ('HTTP ' + res.status)) };
            }
            draftData = data;
        } catch (e) {
            return { status: 'failed', reason: '读取草稿失败：' + e.message };
        }

        // b. 无成品视频：跳过，不提交
        if (!draftData.video || draftData.video.exists === false) {
            return { status: 'skipped', reason: '无成品视频' };
        }

        // c. 组装提交体（草稿优先，缺省回退配置默认值）
        const draft = draftData.draft || {};
        const bili = draftData.bili || {};
        const tags = Array.isArray(draft.tags)
            ? draft.tags
            : (Array.isArray(draft.tags_suggest) ? draft.tags_suggest : []);
        const tid = typeof draft.tid === 'number' ? draft.tid : Number(bili.default_tid || 0);
        const seasonId = typeof draft.season_id === 'number'
            ? draft.season_id
            : Number(bili.default_season_id || 0);
        const copyright = (draft.copyright === 1 || draft.copyright === 2)
            ? draft.copyright
            : (bili.copyright === 1 ? 1 : 2);
        const timing = (typeof draft.timing === 'string' && draft.timing.trim())
            ? draft.timing.trim()
            : null;
        const body = {
            task_id: item.task_id,
            crop_id: draft.crop_id || null,
            title: deriveTitle(draft),
            summary: typeof draft.summary === 'string' ? draft.summary : '',
            tags: tags.map(t => String(t).trim()).filter(Boolean).join(','),
            tid,
            cover_path: draftData.cover || null,
            timing,
            season_id: seasonId || null,
            copyright,
            source: typeof draft.source === 'string' ? draft.source : '',
            auto_archive: !!draft.auto_archive,
            force: false
        };

        // d. 提交
        let submitData;
        try {
            const res = await fetch('/api/publish/submit', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body)
            });
            submitData = await res.json().catch(() => ({}));
            if (res.status === 409) {
                const detail = String(submitData.detail || '');
                return {
                    status: 'skipped',
                    reason: detail.includes('已投稿过') ? '已投稿过' : (detail || '已投稿过')
                };
            }
            if (!res.ok) {
                return { status: 'failed', reason: submitData.detail || ('HTTP ' + res.status) };
            }
        } catch (e) {
            return { status: 'failed', reason: '提交失败：' + e.message };
        }
        if (!submitData || !submitData.publish_id) {
            return { status: 'failed', reason: '提交响应缺少 publish_id' };
        }

        // f. 轮询到终态
        return await pollPublishRecord(submitData.publish_id);
    };

    const showSummary = () => {
        const items = batchPublishItems.value;
        const failedItems = items.filter(i => i.status === 'failed');
        const skippedItems = items.filter(i => i.status === 'skipped');
        batchPublishSummary.success = items.filter(i => i.status === 'success').length;
        batchPublishSummary.failed = failedItems.length;
        batchPublishSummary.skipped = skippedItems.length;
        batchPublishSummary.problems = [
            ...failedItems.map(i => ({ filename: i.filename, result: '失败', reason: i.reason || '未知原因' })),
            ...skippedItems.map(i => ({ filename: i.filename, result: '跳过', reason: i.reason || '未知原因' }))
        ];
        batchPublishSummaryVisible.value = true;
    };

    // 确认后开始：严格串行，一条结束才发下一条
    const startBatchPublish = async () => {
        if (batchPublishRunning.value) return;
        const queue = batchPublishQueue.slice();
        if (queue.length === 0) return;

        batchPublishConfirmVisible.value = false;
        stopRequested = false;
        batchPublishRunning.value = true;
        batchPublishTotal.value = queue.length;
        batchPublishCurrent.value = 0;
        batchPublishCurrentName.value = '';
        batchPublishItems.value = queue.map(item => ({
            task_id: item.task_id,
            filename: item.filename,
            status: 'pending',
            reason: '',
            bvid: ''
        }));

        try {
            for (let i = 0; i < queue.length; i++) {
                if (stopRequested) {
                    for (let j = i; j < queue.length; j++) {
                        batchPublishItems.value[j].status = 'skipped';
                        batchPublishItems.value[j].reason = '已手动停止';
                    }
                    break;
                }
                batchPublishCurrent.value = i + 1;
                batchPublishCurrentName.value = queue[i].filename;
                const entry = batchPublishItems.value[i];
                entry.status = 'running';
                const result = await runOne(queue[i]);
                entry.status = result.status;
                entry.reason = result.reason || '';
                entry.bvid = result.bvid || '';
            }
        } finally {
            batchPublishRunning.value = false;
            batchPublishCurrentName.value = '';
            showSummary();
        }
    };

    // 停止只拦后续条目，不中断当前这条
    const stopBatchPublish = () => {
        if (!batchPublishRunning.value) return;
        stopRequested = true;
        window.ElementPlus.ElMessage.info('将停止后续条目；当前这条继续跑完（要取消请到处理中心）');
    };

    return {
        batchPublishConfirmVisible,
        batchPublishConfirmItems,
        batchPublishMaxConcurrent,
        batchPublishRunning,
        batchPublishTotal,
        batchPublishCurrent,
        batchPublishCurrentName,
        batchPublishItems,
        batchPublishStatusText,
        batchPublishSummaryVisible,
        batchPublishSummary,
        prepareBatchPublish,
        startBatchPublish,
        stopBatchPublish
    };
}
