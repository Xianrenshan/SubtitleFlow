/**
 * app.js - 核心整合入口文件，注册异步模板组件，实现状态分发
 */
import { uploadDB } from './db.js';
import { formatTime, formatFileSize, formatDate } from './utils.js';
import { useConfig } from './modules/useConfig.js';
import { useUpload } from './modules/useUpload.js';
import { useHistory } from './modules/useHistory.js';
import { useCrop } from './modules/useCrop.js';

const { ref, reactive, onMounted, onUnmounted, defineAsyncComponent, provide, inject, watch, computed } = window.Vue;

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

/* ==================== 2. 主 App 创建与挂载 ==================== */

const app = window.Vue.createApp({
    components: {
        UploadTab,
        HistoryTab,
        ConfigTab,
        CropDialog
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
            if (!current || current === '完成' || current === '全部完成') {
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

            // 更新计时器
            if (newTask.status === 'processing' || newTask.status === 'pending') {
                if (newTask.step_started_at) {
                    const startTs = new Date(newTask.step_started_at + 'Z').getTime();
                    if (!isNaN(startTs)) {
                        startElapsedTimer(startTs);
                    }
                }
            } else if (newTask.status === 'success' || newTask.status === 'failed' || newTask.status === 'cancelled') {
                stopElapsedTimer();
                // 如果还有 step_elapsed_sec，保留显示
                if (newTask.step_elapsed_sec) {
                    elapsedSec.value = newTask.step_elapsed_sec;
                }
            }

            // 如果任务完成，清空轮询资源（但轮询由 useUpload 管理，这里只处理 UI）
            if (newTask.status === 'success' || newTask.status === 'failed') {
                // 不停止轮询，由 useUpload 自行判断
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

        const { fetchHistory } = historyModule;

        // 停留在历史标签时定时刷新列表，切走即停
        let historyTimer = null;
        watch(activeTab, (tab) => {
            if (tab === 'history') {
                fetchHistory();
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
            formatTime,
            formatFileSize,
            formatDate,
            ...configModule,
            ...uploadModule,
            ...historyModule,
            ...cropModule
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
            // 清理轮询
            if (uploadModule && uploadModule.clearPolling) {
                uploadModule.clearPolling();
            }
            cropModule.clearCropPolling();
            window.removeEventListener('beforeunload', uploadModule.handleBeforeUnload);
        });

        return {
            activeTab
        };
    }
});

app.use(window.ElementPlus);
app.mount('#app');