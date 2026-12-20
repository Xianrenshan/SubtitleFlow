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

// 定时记忆（新）：时间控件 change 即写，不等提交
const STORAGE_LAST_EDITED_TIMING = 'subtitleflow.bili.last_edited_timing';

// 定时记忆（旧）：只保留读取一版做迁移，新键不存在时才读它
const STORAGE_LAST_TIMING = 'subtitleflow.bili.last_timing';

// 版权记忆：只存最后一次成功提交的版权声明（'1'=自制 / '2'=转载）
const STORAGE_LAST_COPYRIGHT = 'subtitleflow.bili.last_copyright';

// 发布时机记忆：只存最后一次成功提交的时机模式（'now' / 'timing'）
const STORAGE_LAST_TIMING_MODE = 'subtitleflow.bili.last_timing_mode';

// 自动归档记忆：只存最后一次成功提交的勾选状态（'1' / '0'）
const STORAGE_LAST_AUTO_ARCHIVE = 'subtitleflow.bili.auto_archive';

// el-date-picker 的 value-format 产出本地时间字符串，这里也按本地时间解析（不当 UTC）
const parseTiming = (value) => new Date(String(value || '').replace(/-/g, '/'));

// tid / season_id 归一化：正整数或纯数字字符串 → number；其余 → null
const toPositiveInt = (value) => {
    if (typeof value === 'number') return Number.isInteger(value) && value > 0 ? value : null;
    if (typeof value === 'string' && /^[0-9]+$/.test(value.trim())) {
        const n = Number(value.trim());
        return n > 0 ? n : null;
    }
    return null;
};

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

const TIMING_RE = /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/;

// 弹窗默认定时优先级：
//   本条草稿 timing（非空） > localStorage last_edited_timing（格式合法） > 次日 19:00
// 新键不存在时读旧键 last_timing 做迁移。过期时间照样原样回填、不调整，
// 是否合法交由 publishTimingError 标红拦下。
const pickDefaultTiming = (draftTiming) => {
    const fromDraft = String(draftTiming || '').trim();
    if (TIMING_RE.test(fromDraft)) return fromDraft;
    let raw = '';
    try {
        raw = localStorage.getItem(STORAGE_LAST_EDITED_TIMING) || '';
        if (!raw) raw = localStorage.getItem(STORAGE_LAST_TIMING) || '';
    } catch (e) {
        // 隐私模式等场景读不到，走默认值
        return defaultTimingString();
    }
    const value = String(raw).trim();
    if (!TIMING_RE.test(value)) return defaultTimingString();
    return value;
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
    const publishDraftSource = ref('none');  // 草稿来源：saved / file / none（D1 接口字段）
    const publishErrors = ref([]);           // 服务端校验错误：逐条标红，不静默丢弃
    const publishTitles = ref([]);           // 标题候选（radio）
    const publishTitle = ref('');            // 当前选中的标题（可编辑）
    const publishSummary = ref('');
    const publishSource = ref('');           // 转载来源链接（草稿字段，预留编辑入口）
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
    const publishDraftSaved = computed(() => publishDraftSource.value === 'saved');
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
    // 本次提交的版权与时机模式：投稿成功（submitted/published）后写入，防止轮询期间状态被重开弹窗重置
    let pendingCopyrightToRemember = 0;
    let pendingTimingModeToRemember = '';
    // 本次提交的自动归档勾选：同样只在投稿成功后才落盘
    let pendingAutoArchiveToRemember = null;

    // ==================== 编辑即存（D2） ====================
    // 输入类 500ms 防抖，选择类立即 PUT；失败只提示不阻塞提交、不清空用户输入。
    const DRAFT_SAVE_DEBOUNCE_MS = 500;
    let draftSaveTimer = null;
    let pendingDraftPatch = {};
    let hydrating = false;          // 回填/重置期间置 true，watcher 不触发保存
    let timingAutoFill = false;     // 切到「定时发布」自动补时间时，不算用户改时间
    let biliSeasonsLoaded = false;  // 合集列表是否成功加载过（用于剔除已删除的合集）

    const saveDraftPatch = async (patch) => {
        const taskId = currentPublishTaskId.value;
        if (!taskId) return;
        if (!patch || Object.keys(patch).length === 0) return;
        try {
            const res = await fetch('/api/publish/draft/' + encodeURIComponent(taskId), {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(patch)
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
        } catch (e) {
            window.ElementPlus.ElMessage.warning('草稿保存失败: ' + e.message);
        }
    };

    const flushDraftSave = async () => {
        if (draftSaveTimer) {
            clearTimeout(draftSaveTimer);
            draftSaveTimer = null;
        }
        const patch = pendingDraftPatch;
        pendingDraftPatch = {};
        if (Object.keys(patch).length === 0) return;
        await saveDraftPatch(patch);
    };

    const queueDraftPatch = (patch) => {
        Object.assign(pendingDraftPatch, patch);
        if (draftSaveTimer) clearTimeout(draftSaveTimer);
        draftSaveTimer = setTimeout(() => { flushDraftSave(); }, DRAFT_SAVE_DEBOUNCE_MS);
    };

    // 输入类：500ms 防抖
    watch(publishTitle, (value) => {
        if (hydrating) return;
        queueDraftPatch({ title: value });
    }, { flush: 'sync' });

    watch(publishSummary, (value) => {
        if (hydrating) return;
        queueDraftPatch({ summary: value });
    }, { flush: 'sync' });

    watch(publishSource, (value) => {
        if (hydrating) return;
        queueDraftPatch({ source: value });
    }, { flush: 'sync' });

    watch(publishTags, (tags) => {
        if (hydrating) return;
        queueDraftPatch({ tags: [...tags] });
    }, { deep: true, flush: 'sync' });

    // 选择类：立即保存
    watch(publishTid, (tid) => {
        if (hydrating) return;
        saveDraftPatch({ tid: tid || null });
    }, { flush: 'sync' });

    watch(publishManualTid, (raw) => {
        if (hydrating) return;
        const text = String(raw || '').trim();
        if (!text) {
            saveDraftPatch({ tid: publishTid.value || null });
            return;
        }
        // 非法输入由 publishManualTidError 提示，不发送必然 422 的请求
        if (/^\d+$/.test(text) && Number(text) > 0) {
            saveDraftPatch({ tid: Number(text) });
        }
    }, { flush: 'sync' });

    watch(publishCopyright, (value) => {
        if (hydrating) return;
        saveDraftPatch({ copyright: value });
    }, { flush: 'sync' });

    watch(publishVideoSource, (source) => {
        if (hydrating) return;
        saveDraftPatch({
            crop_id: source === 'crop' ? (publishCropId.value || null) : null
        });
    }, { flush: 'sync' });

    watch(publishCropId, (cropId) => {
        if (hydrating) return;
        if (publishVideoSource.value !== 'crop') return;
        saveDraftPatch({ crop_id: cropId || null });
    }, { flush: 'sync' });

    watch(publishSeasonId, (seasonId) => {
        if (hydrating) return;
        saveDraftPatch({ season_id: seasonId || 0 });
    }, { flush: 'sync' });

    watch(publishAutoArchive, (enabled) => {
        if (hydrating) return;
        saveDraftPatch({ auto_archive: !!enabled });
    }, { flush: 'sync' });

    // 时间控件 change：立即写 last_edited_timing，并同步存进本条草稿
    watch(publishTiming, (value) => {
        if (hydrating || timingAutoFill) return;
        const text = String(value || '').trim();
        if (text) {
            try {
                localStorage.setItem(STORAGE_LAST_EDITED_TIMING, text);
            } catch (e) {
                // 写不进去不影响保存
            }
        }
        saveDraftPatch({ timing: text || null });
    }, { flush: 'sync' });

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

    // 关弹窗就停掉基准时钟，别让定时器挂着；顺手把防抖中的输入落盘
    watch(publishDialogVisible, (visible) => {
        if (!visible) {
            clearTimingClock();
            flushDraftSave();
        }
    });

    // 发布时机属选择类：立即保存（立即发布 → 草稿 timing 清空）
    watch(publishTimingMode, (mode) => {
        if (hydrating) return;
        if (mode === 'timing') {
            if (!publishTiming.value) {
                timingAutoFill = true;
                publishTiming.value = pickDefaultTiming();
                timingAutoFill = false;
            }
            saveDraftPatch({ timing: publishTiming.value || null });
        } else {
            saveDraftPatch({ timing: null });
        }
    }, { flush: 'sync' });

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
        hydrating = true;
        if (draftSaveTimer) {
            clearTimeout(draftSaveTimer);
            draftSaveTimer = null;
        }
        pendingDraftPatch = {};
        clearPublishPolling();
        clearTimingClock();
        publishDraft.value = null;
        publishDraftSource.value = 'none';
        publishErrors.value = [];
        publishTitles.value = [];
        publishTitle.value = '';
        publishSummary.value = '';
        publishSource.value = '';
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
        biliSeasonsLoaded = false;
        publishCopyright.value = 2;
        publishArchived.value = false;
        publishAutoArchive.value = pickDefaultAutoArchive();
        // 时机沿用上次成功提交的模式；watch 默认非 immediate，初始赋值不触发，
        // 所以读到 'timing' 时这里直接把定时时间也补上，避免时间框是空的。
        publishTimingMode.value = pickDefaultTimingMode();
        publishTiming.value = publishTimingMode.value === 'timing' ? pickDefaultTiming() : '';
        timingNow.value = Date.now();
        publishProgress.value = null;
    };

    const fetchDraft = async () => {
        const taskId = currentPublishTaskId.value;
        if (!taskId) return;
        hydrating = true;
        publishLoading.value = true;
        try {
            const res = await fetch('/api/publish/draft/' + encodeURIComponent(taskId));
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || '读取文案失败');

            const draft = data.has_draft ? (data.draft || {}) : null;
            publishDraft.value = draft;
            publishDraftSource.value = data.draft_source || 'none';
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

            // 标题：draft.title 优先，并放进候选列表，避免下拉里找不到当前值
            const titles = (draft && Array.isArray(draft.titles))
                ? draft.titles.filter(t => typeof t === 'string' && t.trim())
                : [];
            const draftTitle = (draft && typeof draft.title === 'string' && draft.title.trim())
                ? draft.title : '';
            publishTitles.value = draftTitle && !titles.includes(draftTitle)
                ? [draftTitle, ...titles]
                : titles;
            publishTitle.value = draftTitle || publishTitles.value[0] || '';

            publishSummary.value = (draft && typeof draft.summary === 'string') ? draft.summary : '';
            const draftTags = (draft && Array.isArray(draft.tags))
                ? draft.tags
                : ((draft && Array.isArray(draft.tags_suggest)) ? draft.tags_suggest : []);
            publishTags.value = draftTags.filter(t => typeof t === 'string' && t.trim());
            publishSource.value = (draft && typeof draft.source === 'string') ? draft.source : '';
            publishAds.value = (draft && Array.isArray(draft.ads)) ? draft.ads.filter(a => a && typeof a === 'object') : [];

            // 视频源 / 裁剪版：草稿里的 crop_id 仍在可用裁剪列表里才回填
            const draftCropId = (draft && typeof draft.crop_id === 'string') ? draft.crop_id : '';
            if (draftCropId && publishCrops.value.some(c => c.crop_id === draftCropId)) {
                publishVideoSource.value = 'crop';
                publishCropId.value = draftCropId;
            } else {
                publishVideoSource.value = 'original';
                publishCropId.value = '';
            }

            // 分区优先级：草稿 tid > json 推荐的 tid（后端已按此顺序合并）> bili.default_tid > 0
            const draftTid = draft ? toPositiveInt(draft.tid) : null;
            publishTid.value = draftTid !== null
                ? draftTid
                : (publishBili.value.default_tid || 0);
            publishManualTid.value = '';

            // 合集优先级：草稿 season_id > json 推荐的 season_id > bili.default_season_id > null
            // 草稿里显式存了 0 表示「不进合集」，不再回落到默认值
            const hasDraftSeason = !!draft && draft.season_id !== undefined && draft.season_id !== null;
            publishSeasonId.value = hasDraftSeason
                ? toPositiveInt(draft.season_id)
                : (publishBili.value.default_season_id || null);

            // 版权：草稿保存的 > 上次成功提交的 > 配置默认（1=自制 / 2=转载）
            const savedCopyright = (draft && (draft.copyright === 1 || draft.copyright === 2))
                ? draft.copyright : null;
            publishCopyright.value = savedCopyright !== null
                ? savedCopyright
                : pickDefaultCopyright(publishBili.value.copyright === 1 ? 1 : 2);

            // 自动归档：草稿保存的 > 上次成功提交的勾选
            publishAutoArchive.value = (draft && typeof draft.auto_archive === 'boolean')
                ? draft.auto_archive
                : pickDefaultAutoArchive();

            // 定时：本条草稿 timing（非空）> last_edited_timing > 次日 19:00；过期也原样回填
            publishTiming.value = pickDefaultTiming(draft && draft.timing);
        } catch (e) {
            resetPublishState();
            publishErrors.value = [e.message];
            window.ElementPlus.ElMessage.error('读取发布文案失败: ' + e.message);
        } finally {
            hydrating = false;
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
        biliSeasonsLoaded = false;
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
            biliSeasonsLoaded = true;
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
        // 推荐的 season_id 可能已不在当前合集下拉里（用户删过合集）：回落到 null，不显示无效选项
        if (biliSeasonsLoaded && publishSeasonId.value !== null
            && !biliSeasons.value.some(s => Number(s.season_id) === Number(publishSeasonId.value))) {
            hydrating = true;
            publishSeasonId.value = null;
            hydrating = false;
        }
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
            // 定时时间已在控件 change 时写入 last_edited_timing，提交成功不再写。
            // 版权与时机模式无论立即/定时都在成功时记忆。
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
        // 提交前先 flush 一次待发保存（清掉防抖定时器并立即 PUT），避免保存晚于提交
        await flushDraftSave();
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
                        pendingCopyrightToRemember = 0;
                        pendingTimingModeToRemember = '';
                        pendingAutoArchiveToRemember = null;
                        window.ElementPlus.ElMessage.error('投稿失败: ' + (data.error_message || '未知原因'));
                    } else {
                        // 提交成功只写 copyright / timing_mode / auto_archive；
                        // 定时时间已由控件 change 写入 last_edited_timing，这里不再写。
                        if (pendingCopyrightToRemember === 1 || pendingCopyrightToRemember === 2) {
                            rememberCopyright(pendingCopyrightToRemember);
                        }
                        if (pendingTimingModeToRemember === 'now' || pendingTimingModeToRemember === 'timing') {
                            rememberTimingMode(pendingTimingModeToRemember);
                        }
                        if (pendingAutoArchiveToRemember !== null) {
                            rememberAutoArchive(pendingAutoArchiveToRemember);
                        }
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
        publishDraftSource,
        publishDraftSaved,
        publishErrors,
        publishTitles,
        publishTitle,
        publishSummary,
        publishSource,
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
        clearPublishPolling,
        saveDraftPatch,
        flushDraftSave
    };
}
