/**
 * app.js - 核心整合入口文件，注册异步模板组件，实现状态分发
 */
import { uploadDB } from './db.js';
import { formatTime, formatFileSize, formatDate } from './utils.js';
import { useConfig } from './modules/useConfig.js';
import { useUpload } from './modules/useUpload.js';
import { useHistory } from './modules/useHistory.js';
import { useCrop } from './modules/useCrop.js';
import { useCover } from './modules/useCover.js';
import { usePublish } from './modules/usePublish.js';
import { useBatchPublish } from './modules/useBatchPublish.js';

const { ref, reactive, onMounted, onUnmounted, defineAsyncComponent, provide, inject, watch, computed } = window.Vue;

// 活跃三态：判断"还在跑"只看它，休眠态（uploaded/asr_done/translated）与终态一并视为已落位
// （契约 docs/product-contracts.md「前端展示约定」——不得枚举终态清单）
const ACTIVE_STATUSES = ['uploading', 'pending', 'processing'];

/* ==================== 1. 动态读取外部 HTML 的组件声明 ==================== */

const UploadTab = defineAsyncComponent(async () => {
    const html = await fetch('./templates/upload-tab.html').then(r => r.text());
    return {
        template: html,
        setup() {
            const store = inject('store');
            return { ...store };
        }
    };
});

const HistoryTab = defineAsyncComponent(async () => {
    const html = await fetch('./templates/history-tab.html').then(r => r.text());
    return {
        template: html,
        setup() {
            const store = inject('store');
            return { ...store };
        }
    };
});

const ConfigTab = defineAsyncComponent(async () => {
    const html = await fetch('./templates/config-tab.html').then(r => r.text());
    return {
        template: html,
        setup() {
            const store = inject('store');
            return { ...store };
        }
    };
});

const CropDialog = defineAsyncComponent(async () => {
    const html = await fetch('./templates/crop-dialog.html').then(r => r.text());
    return {
        template: html,
        setup() {
            const store = inject('store');
            return { ...store };
        }
    };
});

const PublishDialog = defineAsyncComponent(async () => {
    const html = await fetch('./templates/publish-dialog.html').then(r => r.text());
    return {
        template: html,
        setup() {
            const store = inject('store');
            return { ...store };
        }
    };
});

let progressCardUid = 0;

// 内联模板，不用 defineAsyncComponent：生产版 Vue 对异步组件加载失败是静默渲染空白，
// 排查不到原因。这里模板只有 30 行，内联最稳。
const ProgressCard = {
        template: `
<div class="progress-card" style="position: relative; text-align: center;">
  <div style="position: relative; width: 180px; height: 180px; margin: 0 auto;">
    <div class="progress-ring">
      <el-progress type="circle" :percentage="percent" :width="180" :stroke-width="12"
                   :color="'url(#gradient-' + uid + ')'"
                   :status="state === 'warning' ? 'warning' : undefined">
        <template #default>
          <div class="progress-center">
            <div class="progress-percent">{{ percent }}%</div>
            <div class="progress-step-name">{{ statusText }}</div>
            <div v-if="extra" style="font-size: 12px; color: var(--success); margin-top: 4px;">{{ extra }}</div>
          </div>
        </template>
      </el-progress>
    </div>
    <div v-if="badge" style="position: absolute; top: -10px; right: -10px; background: var(--accent-cyan); color: white; border-radius: 12px; padding: 2px 10px; font-size: 12px; font-weight: bold; cursor: pointer; box-shadow: 0 2px 8px rgba(0,0,0,0.2);"
         @click="$emit('badge-click')">[{{ badge }}]</div>
    <svg width="0" height="0">
      <defs>
        <linearGradient :id="'gradient-' + uid" x1="0%" y1="0%" x2="100%" y2="0%">
          <stop offset="0%" stop-color="#06b6d4" />
          <stop offset="100%" stop-color="#3b82f6" />
        </linearGradient>
      </defs>
    </svg>
  </div>
  <div v-if="title" style="margin-top: 12px; font-weight: 600; font-size: 13px; word-break: break-word;">{{ title }}</div>
  <div v-if="subtitle" style="margin-top: 4px; font-size: 12px; color: var(--text-secondary); word-break: break-all;">{{ subtitle }}</div>
  <div v-if="$slots.actions" style="margin-top: 12px;">
    <slot name="actions"></slot>
  </div>
</div>`,
        props: {
            percent: { type: Number, default: 0 },
            statusText: { type: String, default: '' },
            title: { type: String, default: '' },
            subtitle: { type: String, default: '' },
            badge: { type: String, default: '' },
            state: { type: String, default: 'normal' },
            extra: { type: String, default: '' }
        },
        emits: ['badge-click'],
        setup() {
            const uid = ++progressCardUid;
            return { uid };
        }
};

/* ==================== 2. 主 App 创建与挂载 ==================== */

const app = window.Vue.createApp({
    components: {
        UploadTab,
        HistoryTab,
        ConfigTab,
        CropDialog,
        PublishDialog,
        ProgressCard
    },
    setup() {
        const activeTab = ref('main');
        const task = ref(null);
        const elapsedSec = ref(0);
        const etaSec = ref(null);
        const skippedWhisper = ref(false);

        let elapsedTimer = null;
        let stepStartTime = null;

        const steps = reactive([
            { label: '格式转换', active: false, completed: false },
            { label: '生成提示词', active: false, completed: false },
            { label: '语音识别', active: false, completed: false },
            { label: '分析与翻译', active: false, completed: false },
            { label: '字幕压制', active: false, completed: false },
        ]);

        /* ========== 步骤更新 ========== */
        const updateSteps = (current) => {
            const map = { '格式转换': 0, '生成ASR提示词': 1, '语音识别': 2, '分析与翻译': 3, '压制字幕': 4 };
            const idx = map[current];
            if (current === '分析与翻译' && !steps[2].completed) {
                skippedWhisper.value = true;
                steps[0].completed = true;
                steps[1].completed = true;
                steps[2].active = false;
                steps[2].completed = true;
                steps[3].active = true;
            } else {
                skippedWhisper.value = false;
                steps.forEach((s, i) => {
                    s.active = (i === idx);
                    s.completed = (i < idx);
                });
            }
            if (!current || current === '完成' || current === '全部完成' || current === '阶段完成') {
                steps.forEach(s => { s.active = false; s.completed = true; });
            }
        };

        /* ========== 计时器控制 ========== */
        const startElapsedTimer = (startTs) => {
            stopElapsedTimer();
            stepStartTime = startTs;
            elapsedTimer = setInterval(() => {
                if (stepStartTime) {
                    elapsedSec.value = (Date.now() - stepStartTime) / 1000;
                }
            }, 200);
        };

        const stopElapsedTimer = () => {
            if (elapsedTimer) {
                clearInterval(elapsedTimer);
                elapsedTimer = null;
            }
        };

        /* ========== 监听 task 变化，自动更新 UI 副作用 ========== */
        watch(task, (newTask) => {
            if (!newTask) {
                // task 被清空
                stopElapsedTimer();
                elapsedSec.value = 0;
                etaSec.value = null;
                steps.forEach(s => { s.active = false; s.completed = false; });
                return;
            }

            // 更新步骤
            if (newTask.current_step) {
                updateSteps(newTask.current_step);
            }

            // 更新 ETA
            etaSec.value = newTask.eta_sec ?? null;

            // 更新计时器：活跃态在跑则随 step_started_at 走表；落位（休眠/终态）即停表
            if (ACTIVE_STATUSES.includes(newTask.status)) {
                if (newTask.step_started_at) {
                    const startTs = new Date(newTask.step_started_at + 'Z').getTime();
                    if (!isNaN(startTs)) {
                        startElapsedTimer(startTs);
                    }
                }
            } else {
                stopElapsedTimer();
                // 如果还有 step_elapsed_sec，保留显示
                if (newTask.step_elapsed_sec) {
                    elapsedSec.value = newTask.step_elapsed_sec;
                }
            }
        }, { deep: true });

        /* ========== 重置主界面 ========== */
        const resetMain = () => {
            task.value = null;
            elapsedSec.value = 0;
            etaSec.value = null;
            skippedWhisper.value = false;
            stopElapsedTimer();

            // 重置上传相关状态（由 useUpload 管理）
            // 这些变量在 useUpload 中，通过 inject 获取后无法直接重置
            // 通过 uploadModule 暴露的方法来重置
            if (uploadModule) {
                uploadModule.selectedFiles.value = [];
                uploadModule.fileList.value = [];
                uploadModule.subtitleFile.value = null;
                uploadModule.subtitleFileList.value = [];
                uploadModule.advancedCollapsed.value = false;
                // 注意：不清理 batchTasks，让用户可以在历史中查看
            }

            steps.forEach(s => { s.active = false; s.completed = false; });
        };

        /* ========== 组合式业务逻辑装配 ========== */
        const configModule = useConfig();

        // useUpload 只接收 task，不再接收 startPolling
        const uploadModule = useUpload(task);

        // 将 uploadModule 暴露给 resetMain 使用
        let uploadModuleRef = uploadModule;

        const historyModule = useHistory();
        const cropModule = useCrop(historyModule.fetchHistory, historyModule.historyTasks);
        // 封面补传：只写 cover_path，与状态机解耦（契约 docs/product-contracts.md「封面」）
        const coverModule = useCover(historyModule.fetchHistory);
        // 发布弹窗：读 _publish.json + 投稿（P2 起含定时与合集）
        const publishModule = usePublish();
        // 批量发布：确认清单提交后端批次队列（E2，进度与停止来自 /api/publish/batch/active）
        const batchPublishModule = useBatchPublish({
            // 批量发布提交成功后与派活一致：清空勾选并刷新列表
            onCommitted: () => {
                if (historyModule.clearSelection) historyModule.clearSelection();
                historyModule.fetchHistory();
            }
        });

        const { fetchHistory } = historyModule;

        /* ========== 批量发布入口（历史页工具栏 → 确认清单 → 后端批次） ========== */
        const canBatchPublish = computed(() =>
            historyModule.selectedSuccessTasks.value.length > 0
            && !batchPublishModule.activeBatch.value
            && !batchPublishModule.batchPublishSubmitting.value);

        const openBatchPublish = () => {
            batchPublishModule.prepareBatchPublish(
                historyModule.selectedIds.value,
                historyModule.historyTasks.value
            );
        };

        // 后台批次结束后刷新历史（自动归档/列表状态可能已变）
        watch(batchPublishModule.activeBatch, (batch, prev) => {
            if (prev && !batch) fetchHistory();
        });

        /* ========== 处理中心活跃发布（D3）：与流水线活跃轮询并行、互不阻塞 ========== */
        const activePublishTasks = ref([]);   // /api/publish/active 原样记录
        const batchDetailVisible = ref(false);
        let activePublishTimer = null;
        let activePublishFetching = false;
        // 取消后先展示「已取消」再移出：本地保留一小段时间，避免下一次轮询立刻抹掉
        let cancelledPublishCards = [];

        // /api/publish/active 不含批次序号与总数：用批次轮询结果补齐，供单卡角标使用
        const enrichWithBatchInfo = (list) => {
            const batch = batchPublishModule.activeBatch.value;
            if (!batch || !Array.isArray(batch.items)) return list;
            const total = Number(batch.total) || batch.items.length;
            const byPublishId = new Map(batch.items.map(item => [item.publish_id, item]));
            return list.map(p => {
                const item = byPublishId.get(p.publish_id);
                if (!item) return p;
                return {
                    ...p,
                    batch_seq: item.batch_seq,
                    total,
                    bvid: p.bvid || item.bvid,
                    error_message: p.error_message || item.error_message
                };
            });
        };

        const batchDetailItems = computed(() => {
            const batch = batchPublishModule.activeBatch.value;
            if (batch) return Array.isArray(batch.items) ? batch.items : [];
            return activePublishTasks.value;
        });

        watch(batchPublishModule.activeBatch, () => {
            activePublishTasks.value = enrichWithBatchInfo(activePublishTasks.value);
        });

        const fetchActivePublishes = async () => {
            if (activePublishFetching) return;
            activePublishFetching = true;
            try {
                const res = await fetch('/api/publish/active');
                if (!res.ok) return;
                const data = await res.json();
                const serverList = Array.isArray(data) ? data : [];
                const now = Date.now();
                cancelledPublishCards = cancelledPublishCards.filter(c => c.until > now);
                const serverIds = new Set(serverList.map(p => p.publish_id));
                const merged = serverList.slice();
                for (const c of cancelledPublishCards) {
                    if (!serverIds.has(c.publish.publish_id)) merged.push(c.publish);
                }
                activePublishTasks.value = enrichWithBatchInfo(merged);
            } catch (e) {
                // 任一失败不影响另一个：保留上一次结果，流水线轮询照常
            } finally {
                activePublishFetching = false;
            }
        };

        const publishPercent = (publish) => {
            const value = Math.round(Number(publish && publish.progress) || 0);
            return Math.max(0, Math.min(100, value));
        };

        const publishStageText = (status) => {
            if (status === 'pending') return '排队中';
            if (status === 'uploading') return '发布中';
            if (status === 'submitting') return '投稿中';
            if (status === 'cancelled') return '已取消';
            if (status === 'submitted') return '已提交';
            if (status === 'published') return '已发布';
            if (status === 'failed') return '失败';
            return status || '';
        };

        const cancelActivePublish = async (publish) => {
            if (!publish || !publish.publish_id) return;
            try {
                const res = await fetch('/api/publish/' + encodeURIComponent(publish.publish_id), {
                    method: 'DELETE'
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) {
                    window.ElementPlus.ElMessage.error(data.detail || '取消发布失败');
                    return;
                }
                const cancelled = { ...publish, status: 'cancelled' };
                activePublishTasks.value = activePublishTasks.value.map(p =>
                    p.publish_id === publish.publish_id ? cancelled : p);
                cancelledPublishCards.push({ publish: cancelled, until: Date.now() + 1500 });
                window.ElementPlus.ElMessage.success('已取消发布');
                setTimeout(() => { fetchActivePublishes(); }, 1600);
            } catch (e) {
                window.ElementPlus.ElMessage.error('取消发布失败: ' + e.message);
            }
        };

        /* ========== 阶段派活装配（历史页工具栏 → 处理中心大卡） ==========
           useHistory 与 useUpload 无共享实例，接线必须落在 app.js 装配层 */
        const DISPATCH_REASON_TEXT = {
            active: '正在处理中，不可派活',
            no_source: '源视频文件缺失',
            no_transcript: '尚未识别（请先派「识别」）',
            no_translation: '尚未翻译（请先派「翻译」）',
            not_found: '任务不存在',
        };
        const describeRejected = (rejected) => (rejected || [])
            .map(r => (r.filename || (r.task_id || '').slice(0, 8)) + ' ' + (DISPATCH_REASON_TEXT[r.reason] || r.reason))
            .join('；');

        const dispatchAndFocus = async (taskIds, stage) => {
            try {
                const res = await fetch('/api/tasks/dispatch', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ task_ids: taskIds, stage })
                });
                const data = await res.json();
                if (!res.ok) {
                    window.ElementPlus.ElMessage.error(data.detail || '派活失败');
                    return;
                }
                const dispatched = data.dispatched || [];
                const rejected = data.rejected || [];
                if (dispatched.length > 0) {
                    if (historyModule.clearSelection) historyModule.clearSelection();
                    // 凭执行组号拉回整组（含已结束成员，N 不缩水），切主页复用现有大卡进度 UI
                    task.value = null;
                    await uploadModule.loadRunGroup(data.run_group_id);
                    activeTab.value = 'main';
                }
                if (dispatched.length > 0 && rejected.length === 0) {
                    window.ElementPlus.ElMessage.success('已派活 ' + dispatched.length + ' 个任务');
                } else if (dispatched.length > 0) {
                    window.ElementPlus.ElMessage.warning(
                        '已派活 ' + dispatched.length + ' 个；' + rejected.length + ' 个被拒绝：'
                        + describeRejected(rejected));
                } else {
                    window.ElementPlus.ElMessage.error('没有任务被派活：' + describeRejected(rejected));
                }
                // 被拒的留在原地
                fetchHistory();
            } catch (e) {
                window.ElementPlus.ElMessage.error('派活失败: ' + e.message);
            }
        };

        // 停留在历史标签时定时刷新列表，切走即停
        let historyTimer = null;
        watch(activeTab, (tab) => {
            if (tab === 'history') {
                fetchHistory();
                // 未匹配封面池与手动绑定候选都不依赖弹窗：切到历史页就拉一次，否则刷新后看不见
                coverModule.fetchPendingCovers();
                coverModule.fetchCoverTaskOptions();
                if (!historyTimer) historyTimer = setInterval(fetchHistory, 5000);
            } else if (historyTimer) {
                clearInterval(historyTimer);
                historyTimer = null;
            }
        });

        // 全局依赖注入：拼装所有需要被组件模板访问的数据与接口
        const rootState = {
            activeTab,
            task,
            elapsedSec,
            etaSec,
            steps,
            skippedWhisper,
            resetMain,
            dispatchAndFocus,
            openBatchPublish,
            canBatchPublish,
            activePublishTasks,
            batchDetailVisible,
            batchDetailItems,
            publishPercent,
            publishStageText,
            cancelActivePublish,
            formatTime,
            formatFileSize,
            formatDate,
            ...configModule,
            ...uploadModule,
            ...historyModule,
            ...cropModule,
            ...coverModule,
            ...publishModule,
            ...batchPublishModule
        };

        // 修复 resetMain 对 uploadModule 的引用
        const originalResetMain = resetMain;
        rootState.resetMain = () => {
            originalResetMain();
        };

        provide('store', rootState);

        onMounted(async () => {
            await uploadDB.init();
            await uploadModule.loadPendingUploads();

            // ========== 自动检测并恢复运行中的任务 ==========
            const restoreActiveTasks = async () => {
            try {
                const activeRes = await fetch('/api/tasks?status=uploading,pending,processing&page=1&page_size=100');
                if (activeRes.ok) {
                    const data = await activeRes.json();
                    if (data.tasks && data.tasks.length > 0) {
                        // 使用 restoreTasksAndPoll 恢复任务并启动轮询
                        await uploadModule.restoreTasksAndPoll(data.tasks);
                        activeTab.value = 'main';

                        // 初始化 task 为第一个 processing 任务
                        const processingTask = data.tasks.find(t => t.status === 'processing');
                        if (processingTask) {
                            // 通过轮询会自然更新 task，这里先设置一个初始值
                            task.value = {
                                task_id: processingTask.task_id,
                                status: processingTask.status,
                                current_step: processingTask.current_step || '准备开始',
                                step_progress: processingTask.progress || 0
                            };
                            // 如果有 step_started_at，启动计时器
                            if (processingTask.step_started_at) {
                                const startTs = new Date(processingTask.step_started_at + 'Z').getTime();
                                if (!isNaN(startTs)) {
                                    startElapsedTimer(startTs);
                                }
                            }
                        } else {
                            // 如果没有 processing，取第一个 pending
                            const pendingTask = data.tasks.find(t => t.status === 'pending');
                            if (pendingTask) {
                                task.value = {
                                    task_id: pendingTask.task_id,
                                    status: pendingTask.status,
                                    current_step: pendingTask.current_step || '等待中',
                                    step_progress: pendingTask.progress || 0
                                };
                            }
                        }
                    }
                }
            } catch (e) {
                console.warn('自动检测后台任务失败:', e);
            }
            };

            // 两个请求并行、互不阻塞：任一失败不影响另一个
            await Promise.allSettled([restoreActiveTasks(), fetchActivePublishes()]);
            if (!activePublishTimer) {
                activePublishTimer = setInterval(fetchActivePublishes, 2000);
            }
            batchPublishModule.startBatchPolling();

            // 加载历史
            fetchHistory();
            configModule.loadConfig();

            window.addEventListener('beforeunload', uploadModule.handleBeforeUnload);
        });

        onUnmounted(() => {
            stopElapsedTimer();
            if (historyTimer) {
                clearInterval(historyTimer);
                historyTimer = null;
            }
            if (activePublishTimer) {
                clearInterval(activePublishTimer);
                activePublishTimer = null;
            }
            batchPublishModule.stopBatchPolling();
            // 清理轮询
            if (uploadModule && uploadModule.clearPolling) {
                uploadModule.clearPolling();
            }
            cropModule.clearCropPolling();
            publishModule.clearPublishPolling();
            window.removeEventListener('beforeunload', uploadModule.handleBeforeUnload);
        });

        return {
            activeTab
        };
    }
});

app.use(window.ElementPlus);
// 子组件模板（upload-tab.html 等）里要用的组件必须全局注册：
// createApp({ components }) 只是根组件的局部注册，不会传给子组件。
app.component('ProgressCard', ProgressCard);
app.mount('#app');