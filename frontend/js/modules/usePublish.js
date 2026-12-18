/**
 * usePublish.js - B站发布弹窗业务 Composable
 *
 * P1：读取 `_publish.json`、分区下拉、投稿后轮询进度。
 * P2：定时发布（默认次日 19:00，+2h ~ +15 天）与合集下拉。
 * 契约见 docs/bilibili-upload-plan.md 第 3.1 / 4.3 / 4.4 / 5 节。
 *
 * 错误分支必须三分：成功 / 业务失败(error) / 未配置或失效的 Cookie(401)，
 * 不允许一律 ElMessage.info 糊过去。
 */
const { ref, computed, watch } = window.Vue;

// 定时窗口与后端一致（backend/api/publish.py MIN/MAX_TIMING_LEAD）；前端只提前拦，后端才是准绳
const TIMING_MIN_MS = 2 * 60 * 60 * 1000;
const TIMING_MAX_MS = 15 * 24 * 60 * 60 * 1000;

// el-date-picker 的 value-format 产出本地时间字符串，这里也按本地时间解析（不当 UTC）
const parseTiming = (value) => new Date(String(value || '').replace(/-/g, '/'));

const formatTiming = (date) => {
    const pad = (n) => String(n).padStart(2, '0');
    return date.getFullYear() + '-' + pad(date.getMonth() + 1) + '-' + pad(date.getDate())
        + ' ' + pad(date.getHours()) + ':' + pad(date.getMinutes()) + ':' + pad(date.getSeconds());
};

// 默认次日 19:00（本地时间）
const defaultTimingString = () => {
    const next = new Date();
    next.setDate(next.getDate() + 1);
    next.setHours(19, 0, 0, 0);
    return formatTiming(next);
};

export function usePublish() {
    const publishDialogVisible = ref(false);
    const currentPublishTaskId = ref('');
    const publishLoading = ref(false);
    const publishSubmitting = ref(false);

    const publishDraft = ref(null);          // 文案草稿（titles/summary/ads/tags_suggest）
    const publishErrors = ref([]);           // 服务端校验错误：逐条标红，不静默丢弃
    const publishTitles = ref([]);           // 标题候选（radio）
    const publishTitle = ref('');            // 当前选中的标题（可编辑）
    const publishSummary = ref('');
    const publishTags = ref([]);
    const publishAds = ref([]);

    const publishVideoSource = ref('original'); // original / crop
    const publishCropId = ref('');
    const publishCrops = ref([]);
    const publishCover = ref('');
    const publishVideoInfo = ref({ original: '', exists: false });
    const publishRecords = ref([]);
    const publishBili = ref({ enabled: false, default_tid: 0, default_season_id: 0 });

    const biliPartitions = ref([]);          // [{tid, name, sub: [{tid, name}]}]
    const biliPartitionsLoaded = ref(false);
    const publishTid = ref(null);            // 选中的分区 tid（null = 用配置默认值）
    // B站 member 端 v2 只返回 5 条「推荐分区」，覆盖不到时用手动 tid；填了就以手动值为准
    const publishManualTid = ref('');
    const publishProgress = ref(null);       // {publish_id, status, progress, bvid, error_message}

    const biliSeasons = ref([]);             // [{season_id, title, video_count}]
    const biliSeasonsLoaded = ref(false);
    const publishSeasonId = ref(null);       // 选中的合集；null = 不进合集
    const publishTiming = ref('');           // 'YYYY-MM-DD HH:mm:ss'（本地时间）
    const timingNow = ref(Date.now());       // 定时窗口校验的时间基准，打开弹窗后定时刷新

    const publishHasDraft = computed(() => !!publishDraft.value);
    const publishCoverName = computed(() => {
        const path = publishCover.value || '';
        return path.split(/[\\/]/).pop() || '';
    });

    // 视频源可用性：原版看 exists，裁剪版必须选中一个
    const publishVideoReady = computed(() => {
        if (publishVideoSource.value === 'crop') return !!publishCropId.value;
        return !!publishVideoInfo.value.exists;
    });

    // 定时窗口校验：与后端同一套规则（+2h ~ +15 天，本地=北京时间）
    const publishTimingError = computed(() => {
        if (!publishTiming.value) return '请选择定时发布时间';
        const ts = parseTiming(publishTiming.value).getTime();
        if (Number.isNaN(ts)) return '定时发布时间格式不正确';
        if (ts < timingNow.value + TIMING_MIN_MS) return '定时发布时间必须晚于当前时间 2 小时（北京时间）';
        if (ts > timingNow.value + TIMING_MAX_MS) return '定时发布时间不能超过当前时间 15 天（北京时间）';
        return '';
    });

    // 手动 tid：留空有效；填了必须是正整数（后端 tid 就是纯数字子分区 id）
    const publishManualTidError = computed(() => {
        const raw = String(publishManualTid.value || '').trim();
        if (!raw) return '';
        return /^\d+$/.test(raw) && Number(raw) > 0 ? '' : '分区 tid 必须是正整数';
    });

    // 实际提交的 tid：手动值优先，其次下拉选项，最后交给配置默认值（0）
    const publishTidValue = computed(() => {
        const raw = String(publishManualTid.value || '').trim();
        if (/^\d+$/.test(raw) && Number(raw) > 0) return Number(raw);
        return publishTid.value || 0;
    });

    const publishCanSubmit = computed(() =>
        publishHasDraft.value
        && !!publishTitle.value.trim()
        && publishVideoReady.value
        && !publishTimingError.value
        && !publishManualTidError.value
        && !publishSubmitting.value);

    const publishProgressText = computed(() => {
        const p = publishProgress.value;
        if (!p) return '';
        if (p.status === 'uploading') return '上传中 ' + (p.progress || 0) + '%';
        if (p.status === 'submitting') return '文件已上传，正在投稿...';
        if (p.status === 'submitted') return '已提交，等待审核';
        if (p.status === 'published') return '已发布';
        if (p.status === 'failed') return '投稿失败：' + (p.error_message || '未知原因');
        return p.status || '';
    });

    let publishPollTimer = null;
    let timingClockTimer = null;

    const clearPublishPolling = () => {
        if (publishPollTimer) {
            clearInterval(publishPollTimer);
            publishPollTimer = null;
        }
    };

    const clearTimingClock = () => {
        if (timingClockTimer) {
            clearInterval(timingClockTimer);
            timingClockTimer = null;
        }
    };

    // 关弹窗就停掉基准时钟，别让定时器挂着
    watch(publishDialogVisible, (visible) => {
        if (!visible) clearTimingClock();
    });

    const resetPublishState = () => {
        clearPublishPolling();
        clearTimingClock();
        publishDraft.value = null;
        publishErrors.value = [];
        publishTitles.value = [];
        publishTitle.value = '';
        publishSummary.value = '';
        publishTags.value = [];
        publishAds.value = [];
        publishVideoSource.value = 'original';
        publishCropId.value = '';
        publishCrops.value = [];
        publishCover.value = '';
        publishVideoInfo.value = { original: '', exists: false };
        publishRecords.value = [];
        publishBili.value = { enabled: false, default_tid: 0, default_season_id: 0 };
        publishTid.value = null;
        publishManualTid.value = '';
        publishSeasonId.value = null;
        publishTiming.value = '';
        timingNow.value = Date.now();
        publishProgress.value = null;    };

    const fetchDraft = async () => {
        const taskId = currentPublishTaskId.value;
        if (!taskId) return;
        publishLoading.value = true;
        try {
            const res = await fetch('/api/publish/draft/' + encodeURIComponent(taskId));
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || '读取文案失败');

            const draft = data.has_draft ? (data.draft || {}) : null;
            publishDraft.value = draft;
            publishErrors.value = data.errors || [];
            publishVideoInfo.value = data.video || { original: '', exists: false };
            publishCover.value = data.cover || '';
            publishRecords.value = data.publishes || [];
            publishBili.value = data.bili || { enabled: false, default_tid: 0, default_season_id: 0 };
            publishCrops.value = (data.crops || []).map(c => ({
                ...c,
                label: (c.output_path || '').split(/[\\/]/).pop() || c.crop_id
            }));

            const titles = (draft && Array.isArray(draft.titles)) ? draft.titles : [];
            publishTitles.value = titles.filter(t => typeof t === 'string' && t.trim());
            publishTitle.value = publishTitles.value[0] || '';
            publishSummary.value = (draft && typeof draft.summary === 'string') ? draft.summary : '';
            publishTags.value = (draft && Array.isArray(draft.tags_suggest)) ? draft.tags_suggest : [];
            publishAds.value = (draft && Array.isArray(draft.ads)) ? draft.ads.filter(a => a && typeof a === 'object') : [];

            publishVideoSource.value = 'original';
            publishCropId.value = '';
            publishTid.value = publishBili.value.default_tid || null;
            // 0 表示不选合集；定时默认次日 19:00
            publishSeasonId.value = publishBili.value.default_season_id || null;
            publishTiming.value = defaultTimingString();
        } catch (e) {
            resetPublishState();
            publishErrors.value = [e.message];
            window.ElementPlus.ElMessage.error('读取发布文案失败: ' + e.message);
        } finally {
            publishLoading.value = false;
        }
    };

    // 分区是公开接口，弹窗首次打开拉一次就够；失败不置 loaded，下次打开重试
    const fetchPartitions = async () => {
        if (biliPartitionsLoaded.value) return;
        try {
            const res = await fetch('/api/bili/partitions');
            const data = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
            biliPartitions.value = data.partitions || [];
            biliPartitionsLoaded.value = true;
        } catch (e) {
            window.ElementPlus.ElMessage.warning('读取分区失败，可稍后重试: ' + e.message);
        }
    };

    // 合集列表需要 Cookie：401 只提示、不拦投稿（留空 = 不进合集）
    const fetchSeasons = async () => {
        if (biliSeasonsLoaded.value) return;
        try {
            const res = await fetch('/api/bili/seasons');
            const data = await res.json().catch(() => ({}));
            if (res.status === 401) {
                window.ElementPlus.ElMessage.warning('未配置 B站 Cookie，合集列表不可用（仍可投稿）');
                return;
            }
            if (!res.ok) throw new Error((data && data.detail) || ('HTTP ' + res.status));
            biliSeasons.value = Array.isArray(data) ? data : ((data && data.seasons) || []);
            biliSeasonsLoaded.value = true;
        } catch (e) {
            window.ElementPlus.ElMessage.warning('读取合集失败，可留空投稿: ' + e.message);
        }
    };

    const openPublishDialog = async (taskId) => {
        currentPublishTaskId.value = taskId;
        resetPublishState();
        publishDialogVisible.value = true;
        // 定时窗口随当前时间推移会失效，弹窗开着时每 30s 刷新基准
        timingClockTimer = setInterval(() => { timingNow.value = Date.now(); }, 30000);
        await Promise.all([fetchDraft(), fetchPartitions(), fetchSeasons()]);
    };

    const submitPublish = async () => {
        if (!publishCanSubmit.value) return;
        publishSubmitting.value = true;
        try {
            const res = await fetch('/api/publish/submit', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    task_id: currentPublishTaskId.value,
                    crop_id: publishVideoSource.value === 'crop' ? (publishCropId.value || null) : null,
                    title: publishTitle.value,
                    summary: publishSummary.value,
                    tags: publishTags.value.join(','),
                    tid: publishTidValue.value,
                    cover_path: publishCover.value || null,
                    timing: publishTiming.value || null,
                    season_id: publishSeasonId.value || null
                })
            });
            const data = await res.json().catch(() => ({}));

            // 401：Cookie 未配置/失效，这是配置问题，不是投稿被拒
            if (res.status === 401) {
                window.ElementPlus.ElMessage.error(
                    data.detail || 'B站 Cookie 未配置或已失效，请先到系统配置页填写 SESSDATA 与 bili_jct');
                return;
            }
            // 其余非 2xx：业务失败（幂等拒绝、视频缺失、B站 报错等），原样透出 detail
            if (!res.ok) {
                window.ElementPlus.ElMessage.error('投稿失败: ' + (data.detail || ('HTTP ' + res.status)));
                return;
            }

            window.ElementPlus.ElMessage.success('已开始上传，进度见弹窗顶部');
            publishProgress.value = {
                publish_id: data.publish_id,
                status: data.status || 'uploading',
                progress: 0,
                bvid: '',
                error_message: ''
            };
            pollPublish(data.publish_id);
        } catch (e) {
            window.ElementPlus.ElMessage.error('提交失败: ' + e.message);
        } finally {
            publishSubmitting.value = false;
        }
    };

    // 轮询发布进度；404 说明记录不存在，立即停，不做无效循环
    const pollPublish = (publishId) => {
        if (!publishId) return;
        clearPublishPolling();
        publishPollTimer = setInterval(async () => {
            try {
                const res = await fetch('/api/publish/' + encodeURIComponent(publishId));
                if (res.status === 404) {
                    clearPublishPolling();
                    return;
                }
                if (!res.ok) return;
                const data = await res.json();
                publishProgress.value = { ...(publishProgress.value || {}), ...data };
                if (['submitted', 'published', 'failed'].includes(data.status)) {
                    clearPublishPolling();
                    if (data.status === 'failed') {
                        window.ElementPlus.ElMessage.error('投稿失败: ' + (data.error_message || '未知原因'));
                    } else if (data.bvid) {
                        window.ElementPlus.ElMessage.success('投稿成功: BV ' + data.bvid);
                    }
                }
            } catch (e) {
                clearPublishPolling();
            }
        }, 2000);
    };

    return {
        publishDialogVisible,
        currentPublishTaskId,
        publishLoading,
        publishSubmitting,
        publishDraft,
        publishErrors,
        publishTitles,
        publishTitle,
        publishSummary,
        publishTags,
        publishAds,
        publishVideoSource,
        publishCropId,
        publishCrops,
        publishCover,
        publishVideoInfo,
        publishRecords,
        publishBili,
        biliPartitions,
        publishTid,
        publishManualTid,
        publishManualTidError,
        biliSeasons,
        publishSeasonId,
        publishTiming,
        publishProgress,
        publishHasDraft,
        publishCoverName,
        publishVideoReady,
        publishCanSubmit,
        publishTimingError,
        publishProgressText,
        openPublishDialog,
        fetchDraft,
        fetchPartitions,
        fetchSeasons,
        submitPublish,
        pollPublish,
        clearPublishPolling
    };
}
