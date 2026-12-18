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

// 标签规则与 backend/publishing/draft.py: validate_tags 同一套（1–10 个，逗号拼接 ≤200 字），
// 改一处必须同步另一处，否则弹窗放行的数据会在服务端文案校验里对不上。
const TAG_MIN_COUNT = 1;
const TAG_MAX_COUNT = 10;
const TAG_MAX_CHARS = 200;

// 分区记忆：只存最后一次选的子分区 tid，不新增配置键
const LAST_TID_KEY = 'subtitleflow.bili.last_tid';

// 定时记忆：只存最后一次「定时发布」成功提交的时间串（立即发布不写）
const STORAGE_LAST_TIMING = 'subtitleflow.bili.last_timing';

// 版权记忆：只存最后一次成功提交的版权声明（'1'=自制 / '2'=转载）
const STORAGE_LAST_COPYRIGHT = 'subtitleflow.bili.last_copyright';

// 发布时机记忆：只存最后一次成功提交的时机模式（'now' / 'timing'）
const STORAGE_LAST_TIMING_MODE = 'subtitleflow.bili.last_timing_mode';

// 自动归档记忆：只存最后一次成功提交的勾选状态（'1' / '0'）
const STORAGE_LAST_AUTO_ARCHIVE = 'subtitleflow.bili.auto_archive';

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

// 弹窗默认定时：优先沿用上次成功发布的「钟点」，日期自动落到最近可用的一天；
// 没有记忆、格式不合法或顺延超窗一律回退次日 19:00。
const pickDefaultTiming = () => {
    let raw = '';
    try {
        raw = localStorage.getItem(STORAGE_LAST_TIMING) || '';
    } catch (e) {
        // 隐私模式等场景读不到，走默认值
        return defaultTimingString();
    }
    const m = /^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})$/.exec(String(raw).trim());
    if (!m) return defaultTimingString();
    const hours = Number(m[4]);
    const minutes = Number(m[5]);
    const seconds = Number(m[6]);
    if (hours > 23 || minutes > 59 || seconds > 59) return defaultTimingString();

    const now = Date.now();
    const candidate = new Date();
    candidate.setHours(hours, minutes, seconds, 0);
    // 该钟点距现在不足 2 小时就顺延一天，直到满足 >= 当前 + 2 小时（跨月/跨年由 Date 处理）
    while (candidate.getTime() < now + TIMING_MIN_MS) {
        candidate.setDate(candidate.getDate() + 1);
    }
    // 顺延后仍超出 +15 天（正常不会发生）→ 回退默认值，保证弹窗不带着非法时间
    if (candidate.getTime() > now + TIMING_MAX_MS) return defaultTimingString();
    return formatTiming(candidate);
};

// 版权声明默认值：上次成功提交过就用它，否则用 draft 接口给的配置默认值
const pickDefaultCopyright = (fallback) => {
    try {
        const raw = localStorage.getItem(STORAGE_LAST_COPYRIGHT) || '';
        if (raw === '1' || raw === '2') return Number(raw);
    } catch (e) {
        // 读不到就用配置默认值
    }
    return fallback;
};

// 发布时机默认值：上次成功提交过就用它，否则「立即发布」
const pickDefaultTimingMode = () => {
    try {
        const raw = localStorage.getItem(STORAGE_LAST_TIMING_MODE) || '';
        if (raw === 'now' || raw === 'timing') return raw;
    } catch (e) {
        // 读不到就用立即发布
    }
    return 'now';
};

// 自动归档默认值：上次成功提交过勾选就继续勾着，否则默认不勾
const pickDefaultAutoArchive = () => {
    try {
        return localStorage.getItem(STORAGE_LAST_AUTO_ARCHIVE) === '1';
    } catch (e) {
        return false;
    }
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
    const publishTags = ref([]);             // 标签（可增删，提交前按 TAG_* 规则校验）
    const publishNewTag = ref('');           // 标签输入框的临时值
    const publishAds = ref([]);

    const publishVideoSource = ref('original'); // original / crop
    const publishCropId = ref('');
    const publishCrops = ref([]);
    const publishCover = ref('');
    const publishVideoInfo = ref({ original: '', exists: false });
    const publishRecords = ref([]);
    const publishBili = ref({ enabled: false, default_tid: 0, default_season_id: 0, copyright: 2 });

    const biliPartitions = ref([]);          // [{tid, name, sub: [{tid, name}]}]
    const biliPartitionsLoaded = ref(false);
    const publishTid = ref(null);            // 选中的分区 tid（null = 用配置默认值）
    // 手动 tid 优先级最高：填了就以手动值为准（静态分区表覆盖不到时用）
    const publishManualTid = ref('');
    const publishProgress = ref(null);       // {publish_id, status, progress, bvid, error_message}

    const biliSeasons = ref([]);             // [{season_id, title, video_count}]
    const biliSeasonsLoading = ref(false);   // 合集「刷新」按钮的 loading 态
    const publishSeasonId = ref(null);       // 选中的合集；null = 不进合集
    const publishCopyright = ref(2);         // 版权声明：1=自制 / 2=转载（默认取配置 bili.copyright）
    const publishTimingMode = ref('now');    // 'now' = 立即发布 / 'timing' = 定时发布
    const publishTiming = ref('');           // 'YYYY-MM-DD HH:mm:ss'（本地时间）
    const publishAutoArchive = ref(false);   // 提交后自动归档（记忆上次成功提交的选择）
    const publishArchived = ref(false);      // 任务已归档：弹窗整体置灰，先恢复再投稿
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

    // 定时窗口校验：与后端同一套规则（+2h ~ +15 天，本地=北京时间）。
    // 只有「定时发布」才校验；「立即发布」永远无错，提交时 timing 传 null。
    const publishTimingError = computed(() => {
        if (publishTimingMode.value === 'now') return '';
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

    // 标签校验：至少 1 个、最多 10 个、逗号拼接后 ≤200 字（规则同 backend/publishing/draft.py）
    const publishTagsError = computed(() => {
        const tags = publishTags.value.map(t => String(t).trim()).filter(Boolean);
        if (tags.length < TAG_MIN_COUNT) return `至少填 ${TAG_MIN_COUNT} 个标签`;
        if (tags.length > TAG_MAX_COUNT) return `标签最多 ${TAG_MAX_COUNT} 个（当前 ${tags.length} 个）`;
        const joined = tags.join(',');
        if (joined.length > TAG_MAX_CHARS) {
            return `标签逗号拼接后不能超过 ${TAG_MAX_CHARS} 字（当前 ${joined.length} 字）`;
        }
        return '';
    });

    // 新增标签：去空白、去重；满 10 个时明确提示，不静默吞掉
    const addTag = (text) => {
        const tag = String(text || '').trim();
        if (!tag) return;
        if (publishTags.value.includes(tag)) {
            publishNewTag.value = '';
            return;
        }
        if (publishTags.value.length >= TAG_MAX_COUNT) {
            window.ElementPlus.ElMessage.warning(`标签最多 ${TAG_MAX_COUNT} 个`);
            return;
        }
        publishTags.value.push(tag);
        publishNewTag.value = '';
    };

    const removeTag = (tag) => {
        publishTags.value = publishTags.value.filter(t => t !== tag);
    };

    const publishCanSubmit = computed(() =>
        publishHasDraft.value
        && !publishArchived.value
        && !!publishTitle.value.trim()
        && publishVideoReady.value
        && !publishTimingError.value
        && !publishManualTidError.value
        && !publishTagsError.value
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
    // 本次提交的定时时间：只有「定时发布」且投稿走到 submitted/published 才写进 localStorage
    let pendingTimingToRemember = '';
    // 本次提交的版权与时机模式：投稿成功（submitted/published）后写入，防止轮询期间状态被重开弹窗重置
    let pendingCopyrightToRemember = 0;
    let pendingTimingModeToRemember = '';
    // 本次提交的自动归档勾选：同样只在投稿成功后才落盘
    let pendingAutoArchiveToRemember = null;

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

    // 切到「定时发布」时补默认时间：有记忆就沿用上次钟点，否则次日 19:00
    watch(publishTimingMode, (mode) => {
        if (mode === 'timing') {
            publishTiming.value = pickDefaultTiming();
        }
    });

    // 记住上次「手动」选的分区（localStorage，不新增配置键）。
    // 只在用户改动下拉时写入，程序回填的默认值不算「上次选择」，否则改 bili.default_tid 会永久失效。
    const rememberTid = (tid) => {
        if (!tid) return;
        try {
            localStorage.setItem(LAST_TID_KEY, String(tid));
        } catch (e) {
            // 隐私模式等场景写不进去，不影响投稿
        }
    };

    const readRememberedTid = () => {
        try {
            const raw = localStorage.getItem(LAST_TID_KEY) || '';
            return /^\d+$/.test(raw) && Number(raw) > 0 ? Number(raw) : null;
        } catch (e) {
            return null;
        }
    };

    // 记住上次成功发布的定时时间（立即发布不写，值留空时也不写）
    const rememberTiming = (value) => {
        if (!value) return;
        try {
            localStorage.setItem(STORAGE_LAST_TIMING, String(value));
        } catch (e) {
            // 写不进去不影响投稿
        }
    };

    // 记住上次成功提交的版权声明（无论自制/转载都写）
    const rememberCopyright = (value) => {
        try {
            localStorage.setItem(STORAGE_LAST_COPYRIGHT, String(value));
        } catch (e) {
            // 写不进去不影响投稿
        }
    };

    // 记住上次成功提交的发布时机（立即与定时都写）
    const rememberTimingMode = (mode) => {
        try {
            localStorage.setItem(STORAGE_LAST_TIMING_MODE, String(mode));
        } catch (e) {
            // 写不进去不影响投稿
        }
    };

    // 记住上次成功提交的自动归档勾选
    const rememberAutoArchive = (enabled) => {
        try {
            localStorage.setItem(STORAGE_LAST_AUTO_ARCHIVE, enabled ? '1' : '0');
        } catch (e) {
            // 写不进去不影响投稿
        }
    };

    const resetPublishState = () => {
        clearPublishPolling();
        clearTimingClock();
        publishDraft.value = null;
        publishErrors.value = [];
        publishTitles.value = [];
        publishTitle.value = '';
        publishSummary.value = '';
        publishTags.value = [];
        publishNewTag.value = '';
        publishAds.value = [];
        publishVideoSource.value = 'original';
        publishCropId.value = '';
        publishCrops.value = [];
        publishCover.value = '';
        publishVideoInfo.value = { original: '', exists: false };
        publishRecords.value = [];
        publishBili.value = { enabled: false, default_tid: 0, default_season_id: 0, copyright: 2 };
        publishTid.value = null;
        publishManualTid.value = '';
        publishSeasonId.value = null;
        publishCopyright.value = 2;
        publishArchived.value = false;
        publishAutoArchive.value = pickDefaultAutoArchive();
        // 时机沿用上次成功提交的模式；watch 默认非 immediate，初始赋值不触发，
        // 所以读到 'timing' 时这里直接把定时时间也补上，避免时间框是空的。
        publishTimingMode.value = pickDefaultTimingMode();
        publishTiming.value = publishTimingMode.value === 'timing' ? pickDefaultTiming() : '';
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
            publishArchived.value = !!data.archived;
            publishErrors.value = data.errors || [];
            publishVideoInfo.value = data.video || { original: '', exists: false };
            publishCover.value = data.cover || '';
            publishRecords.value = data.publishes || [];
            publishBili.value = data.bili || { enabled: false, default_tid: 0, default_season_id: 0, copyright: 2 };
            publishCrops.value = (data.crops || []).map(c => ({
                ...c,
                label: (c.output_path || '').split(/[\\/]/).pop() || c.crop_id
            }));

            const titles = (draft && Array.isArray(draft.titles)) ? draft.titles : [];
            publishTitles.value = titles.filter(t => typeof t === 'string' && t.trim());
            publishTitle.value = publishTitles.value[0] || '';
            publishSummary.value = (draft && typeof draft.summary === 'string') ? draft.summary : '';
            publishTags.value = (draft && Array.isArray(draft.tags_suggest))
                ? draft.tags_suggest.filter(t => typeof t === 'string' && t.trim())
                : [];
            publishAds.value = (draft && Array.isArray(draft.ads)) ? draft.ads.filter(a => a && typeof a === 'object') : [];

            publishVideoSource.value = 'original';
            publishCropId.value = '';
            // 分区默认值优先级：手动 tid（提交时最高）> 记忆的上次选择 > bili.default_tid > 空
            publishTid.value = readRememberedTid() || publishBili.value.default_tid || null;
            // 0 表示不选合集；定时默认沿用上次钟点（无记忆则次日 19:00）
            publishSeasonId.value = publishBili.value.default_season_id || null;
            // 版权声明默认值：上次成功提交的版权 > 配置默认（1=自制 / 2=转载）
            publishCopyright.value = pickDefaultCopyright(publishBili.value.copyright === 1 ? 1 : 2);
            publishTiming.value = pickDefaultTiming();
        } catch (e) {
            resetPublishState();
            publishErrors.value = [e.message];
            window.ElementPlus.ElMessage.error('读取发布文案失败: ' + e.message);
        } finally {
            publishLoading.value = false;
        }
    };

    // 分区表是随前端发布的静态文件（frontend/data/bili-partitions.json，
    // 一次性抓取自 bilibili-API-collect《视频分区一览》），运行时不联网、不需要 Cookie。
    // 旧的 /api/bili/partitions 只返回 5 条「推荐分区」，不再作为下拉数据源。
    const fetchPartitions = async () => {
        if (biliPartitionsLoaded.value) return;
        try {
            const res = await fetch('./data/bili-partitions.json');
            const data = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error('HTTP ' + res.status);
            biliPartitions.value = Array.isArray(data.partitions) ? data.partitions : [];
            if (biliPartitions.value.length === 0) throw new Error('分区表为空');
            biliPartitionsLoaded.value = true;
        } catch (e) {
            window.ElementPlus.ElMessage.warning('读取分区表失败，可直接填 tid: ' + e.message);
        }
    };

    // 合集列表需要 Cookie：401 只提示、不拦投稿（留空 = 不进合集）。
    // 每次调用都真实请求（后端无缓存）；失败时保留上一次成功的列表，不清空。
    const fetchSeasons = async () => {
        biliSeasonsLoading.value = true;
        try {
            const res = await fetch('/api/bili/seasons');
            const data = await res.json().catch(() => ({}));
            if (res.status === 401) {
                window.ElementPlus.ElMessage.warning('未配置 B站 Cookie，合集列表不可用（仍可投稿）');
                return;
            }
            if (!res.ok) throw new Error((data && data.detail) || ('HTTP ' + res.status));
            const list = Array.isArray(data) ? data : ((data && data.seasons) || []);
            biliSeasons.value = Array.isArray(list) ? list : [];
        } catch (e) {
            window.ElementPlus.ElMessage.warning('读取合集失败，可留空投稿: ' + e.message);
        } finally {
            biliSeasonsLoading.value = false;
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

    // 真正的提交动作。force=true 只由「仍要重发」二次确认后传入，
    // 请求体其余字段与首次提交完全一致，仅多一个 force: true（后端幂等开关，本层不改契约）。
    // 返回 'force' 表示被幂等规则拦下（409 已投稿过），由调用方弹确认框，不走通用错误提示。
    const doSubmit = async (force) => {
        // 标签不满足「1–10 个、逗号拼接 ≤200 字」时阻止提交并说明原因，不静默拦下
        if (publishTagsError.value) {
            window.ElementPlus.ElMessage.warning(publishTagsError.value);
            return;
        }
        if (!publishCanSubmit.value) return;
        publishSubmitting.value = true;
        pendingTimingToRemember = '';
        pendingCopyrightToRemember = 0;
        pendingTimingModeToRemember = '';
        pendingAutoArchiveToRemember = null;
        try {
            const res = await fetch('/api/publish/submit', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    task_id: currentPublishTaskId.value,
                    crop_id: publishVideoSource.value === 'crop' ? (publishCropId.value || null) : null,
                    title: publishTitle.value,
                    summary: publishSummary.value,
                    tags: publishTags.value.map(t => String(t).trim()).filter(Boolean).join(','),
                    tid: publishTidValue.value,
                    cover_path: publishCover.value || null,
                    // 立即发布传 null（后端按「不定时」处理）；只有定时模式才传时间串
                    timing: publishTimingMode.value === 'timing' ? (publishTiming.value || null) : null,
                    season_id: publishSeasonId.value || null,
                    copyright: publishCopyright.value,
                    auto_archive: !!publishAutoArchive.value,
                    force: !!force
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
                const detail = String(data.detail || ('HTTP ' + res.status));
                // 幂等拒绝：单条投稿交给调用方弹「仍要重发」确认框，这里不弹错误提示，
                // 避免和二次确认框叠在一起。force 重试仍被拒就正常报错，不再循环。
                if (!force && res.status === 409 && detail.includes('已投稿过')) return 'force';
                window.ElementPlus.ElMessage.error('投稿失败: ' + detail);
                return;
            }

            window.ElementPlus.ElMessage.success('已开始上传，进度见弹窗顶部');
            // 立即发布（timing 传 null）不记忆时间；定时发布等 poll 拿到 submitted/published 再落盘。
            // 版权与时机模式无论立即/定时都在成功时记忆。
            pendingTimingToRemember = publishTimingMode.value === 'timing' ? (publishTiming.value || '') : '';
            pendingCopyrightToRemember = publishCopyright.value;
            pendingTimingModeToRemember = publishTimingMode.value;
            pendingAutoArchiveToRemember = publishAutoArchive.value;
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

    // 投稿入口（模板 @click 直接调它，保持无参签名，避免把 MouseEvent 当 force 传下去）：
    // 先按正常流程提交；被幂等规则拦下（409 已投稿过）时弹二次确认，确认后带 force: true 重发一次。
    // 批量场景没有这条路径——批量遇到 409 仍按拒绝/跳过处理，不带 force。
    const submitPublish = async () => {
        const result = await doSubmit(false);
        if (result !== 'force') return;
        try {
            await window.ElementPlus.ElMessageBox.confirm(
                '该视频已投稿过，继续将在 B站 生成一条重复稿件，旧稿需自行删除。',
                '确认强制重发？',
                {
                    confirmButtonText: '仍要重发',
                    cancelButtonText: '取消',
                    type: 'warning'
                }
            );
        } catch (e) {
            // 关掉确认框 / 点取消：什么都不做，保持原状
            window.ElementPlus.ElMessage.info('已取消重发');
            return;
        }
        await doSubmit(true);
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
                        pendingTimingToRemember = '';
                        pendingCopyrightToRemember = 0;
                        pendingTimingModeToRemember = '';
                        pendingAutoArchiveToRemember = null;
                        window.ElementPlus.ElMessage.error('投稿失败: ' + (data.error_message || '未知原因'));
                    } else {
                        // 定时发布真正成功提交后才记忆时间；立即发布 pendingTimingToRemember 为空，不写。
                        // 版权与时机模式无论立即/定时都记忆。
                        rememberTiming(pendingTimingToRemember);
                        if (pendingCopyrightToRemember === 1 || pendingCopyrightToRemember === 2) {
                            rememberCopyright(pendingCopyrightToRemember);
                        }
                        if (pendingTimingModeToRemember === 'now' || pendingTimingModeToRemember === 'timing') {
                            rememberTimingMode(pendingTimingModeToRemember);
                        }
                        if (pendingAutoArchiveToRemember !== null) {
                            rememberAutoArchive(pendingAutoArchiveToRemember);
                        }
                        pendingTimingToRemember = '';
                        pendingCopyrightToRemember = 0;
                        pendingTimingModeToRemember = '';
                        pendingAutoArchiveToRemember = null;
                        if (data.bvid) {
                            window.ElementPlus.ElMessage.success('投稿成功: BV ' + data.bvid);
                        }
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
        publishNewTag,
        publishTagsError,
        addTag,
        removeTag,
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
        rememberTid,
        biliSeasons,
        biliSeasonsLoading,
        publishSeasonId,
        publishCopyright,
        publishTimingMode,
        publishTiming,
        publishAutoArchive,
        publishArchived,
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
