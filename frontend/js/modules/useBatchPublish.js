/**
 * useBatchPublish.js - 历史页批量发布：确认清单 + 后端批次队列（E2）
 *
 * 契约见 docs/publish-queue-plan.md 第 6 / 7 节：
 * - 点「开始发布」只 POST /api/publish/batch，把清单与草稿快照交给后端 worker；
 * - 进度与停止都来自后端（GET /api/publish/batch/active），刷新页面自动恢复；
 * - 返回的 skipped 明细展示在汇总弹窗；
 * - 「本批全部自动归档」覆盖各条草稿，记忆在 localStorage。
 */
const { ref, reactive, computed } = window.Vue;

const AUTO_ARCHIVE_ALL_KEY = 'subtitleflow.bili.batch_auto_archive';
const BATCH_POLL_INTERVAL_MS = 2000;
const BATCH_TERMINAL_STATUSES = ['submitted', 'published', 'failed', 'cancelled'];

const deriveTitle = (draft) => {
    if (!draft || typeof draft !== 'object') return '';
    if (typeof draft.title === 'string' && draft.title.trim()) return draft.title.trim();
    if (Array.isArray(draft.titles) && typeof draft.titles[0] === 'string') {
        return draft.titles[0].trim();
    }
    return '';
};

export function useBatchPublish(options = {}) {
    const batchPublishConfirmVisible = ref(false);
    const batchPublishConfirmItems = ref([]);   // [{task_id, filename, title, timing}]
    const batchPublishMaxConcurrent = ref(1);   // 仅读取展示；>1 暂不生效（固定串行）
    const batchPublishSubmitting = ref(false);
    const batchPublishAutoArchiveAll = ref(localStorage.getItem(AUTO_ARCHIVE_ALL_KEY) === '1');

    const activeBatch = ref(null);              // /api/publish/batch/active 的首个批次（含 items）

    const batchPublishSummaryVisible = ref(false);
    const batchPublishSummary = reactive({ queued: 0, skipped: 0, problems: [] });

    let batchPollTimer = null;
    let batchPollFetching = false;

    const batchProgressText = computed(() => {
        const batch = activeBatch.value;
        if (!batch) return '';
        const items = Array.isArray(batch.items) ? batch.items : [];
        const total = Number(batch.total) || items.length;
        const current = items.find(i => i.status === 'uploading' || i.status === 'submitting')
            || items.find(i => i.status === 'pending');
        const done = items.filter(i => BATCH_TERMINAL_STATUSES.includes(i.status)).length;
        const n = current && current.batch_seq ? current.batch_seq : done;
        const currentLabel = current
            ? (current.filename || current.title || current.task_id || '')
            : '收尾中';
        const stopHint = batch.stop_requested ? '（正在停止）' : '';
        return '本批 ' + n + '/' + total + ' · 当前 ' + currentLabel + stopHint;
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
        if (batchPublishSubmitting.value) {
            window.ElementPlus.ElMessage.warning('正在提交批量发布');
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
        const [previews] = await Promise.all([
            Promise.all(queue.map(item => fetchDraftPreview(item))),
            readMaxConcurrent()
        ]);
        batchPublishConfirmItems.value = previews;
        batchPublishConfirmVisible.value = true;
    };

    const onBatchAutoArchiveAllChange = (value) => {
        localStorage.setItem(AUTO_ARCHIVE_ALL_KEY, value ? '1' : '0');
    };

    // 确认后提交到后端批次队列，不再由前端串行循环
    const startBatchPublish = async () => {
        if (batchPublishSubmitting.value) return;
        const taskIds = batchPublishConfirmItems.value.map(item => item.task_id);
        if (taskIds.length === 0) return;

        batchPublishSubmitting.value = true;
        try {
            const res = await fetch('/api/publish/batch', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    task_ids: taskIds,
                    auto_archive_all: !!batchPublishAutoArchiveAll.value
                })
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) {
                window.ElementPlus.ElMessage.error(data.detail || ('提交失败（HTTP ' + res.status + '）'));
                return;
            }

            localStorage.setItem(AUTO_ARCHIVE_ALL_KEY, batchPublishAutoArchiveAll.value ? '1' : '0');
            batchPublishConfirmVisible.value = false;

            const queued = Number(data.queued) || 0;
            const skipped = Array.isArray(data.skipped) ? data.skipped : [];
            if (queued > 0) {
                window.ElementPlus.ElMessage.success(
                    '已提交到后台，共 ' + queued + ' 条；可关闭页面，进度见处理中心');
            } else if (skipped.length > 0) {
                window.ElementPlus.ElMessage.warning('没有可提交的条目');
            }

            batchPublishSummary.queued = queued;
            batchPublishSummary.skipped = skipped.length;
            batchPublishSummary.problems = skipped.map(item => ({
                filename: item.filename || item.task_id,
                result: '跳过',
                reason: item.reason || '不满足发布条件'
            }));
            if (skipped.length > 0) {
                batchPublishSummaryVisible.value = true;
            }
            await fetchActiveBatch();
            // 提交成功后清空历史页勾选并刷新列表：勾选状态已交给后端批次队列
            if (queued > 0 && typeof options.onCommitted === 'function') {
                options.onCommitted();
            }
        } catch (e) {
            window.ElementPlus.ElMessage.error('提交失败：' + e.message);
        } finally {
            batchPublishSubmitting.value = false;
        }
    };

    const fetchActiveBatch = async () => {
        if (batchPollFetching) return;
        batchPollFetching = true;
        try {
            const res = await fetch('/api/publish/batch/active');
            if (!res.ok) return;
            const data = await res.json().catch(() => []);
            const list = Array.isArray(data) ? data : [];
            activeBatch.value = list.length > 0 ? list[0] : null;
        } catch (e) {
            // 网络抖动保留上一次状态，下个周期再试
        } finally {
            batchPollFetching = false;
        }
    };

    const stopActiveBatch = async () => {
        const batch = activeBatch.value;
        if (!batch || !batch.batch_id) return;
        try {
            const res = await fetch('/api/publish/batch/' + encodeURIComponent(batch.batch_id) + '/stop', {
                method: 'POST'
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) {
                window.ElementPlus.ElMessage.error(data.detail || '停止失败');
                return;
            }
            window.ElementPlus.ElMessage.info('已请求停止，当前条跑完即止');
            await fetchActiveBatch();
        } catch (e) {
            window.ElementPlus.ElMessage.error('停止失败: ' + e.message);
        }
    };

    const startBatchPolling = () => {
        if (batchPollTimer) return;
        fetchActiveBatch();
        batchPollTimer = setInterval(fetchActiveBatch, BATCH_POLL_INTERVAL_MS);
    };

    const stopBatchPolling = () => {
        if (batchPollTimer) {
            clearInterval(batchPollTimer);
            batchPollTimer = null;
        }
    };

    return {
        batchPublishConfirmVisible,
        batchPublishConfirmItems,
        batchPublishMaxConcurrent,
        batchPublishSubmitting,
        batchPublishAutoArchiveAll,
        activeBatch,
        batchProgressText,
        batchPublishSummaryVisible,
        batchPublishSummary,
        prepareBatchPublish,
        onBatchAutoArchiveAllChange,
        startBatchPublish,
        fetchActiveBatch,
        stopActiveBatch,
        startBatchPolling,
        stopBatchPolling
    };
}
