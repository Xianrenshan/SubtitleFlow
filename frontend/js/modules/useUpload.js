/**
 * useUpload.js - 视频与字幕文件上传 Composable
 * 支持批量上传、串行处理、分片进度累计展示
 */
import { uploadDB } from '../db.js';

const { ref, reactive, computed } = window.Vue;

const CHUNK_SIZE = 5 * 1024 * 1024;
const CHUNK_THRESHOLD = 5 * 1024 * 1024;
const MAX_CONCURRENT_UPLOADS = 3;

export function useUpload(task) {
    const fileList = ref([]);
    const selectedFiles = ref([]);
    const uploading = ref(false);
    const uploadChunkProgress = reactive({ uploaded: 0, total: 0 });
    const pendingUploads = ref([]);
    const advancedCollapsed = ref(false);
    const subtitleFile = ref(null);
    const subtitleFileList = ref([]);
    const batchTasks = ref([]);
    const pollingTimer = ref(null);
    const batchDialogVisible = ref(false);

    // 上传模式：auto=上传完成即自动处理（默认，现状）；upload_only=仅上传，落库后等派活
    const uploadMode = ref('auto');

    // 判断"任务是否还在跑"只看活跃三态：新增休眠态（uploaded/asr_done/translated）天然免疫。
    // 轮询停表、角标 [n/N] 的完成判断一律用它，不得再枚举终态清单（契约 docs/product-contracts.md「前端展示约定」）
    const isActive = (t) => ['uploading', 'pending', 'processing'].includes(t.status);

    let isUploadingFlag = false;

    // 计算当前批次索引（第一个 processing 任务的序号）
    const currentBatchIndex = computed(() => {
        const idx = batchTasks.value.findIndex(t => t.status === 'processing');
        if (idx !== -1) return idx + 1;
        // 整组都离开活跃态（休眠/终态）→ [N/N]
        if (batchTasks.value.length > 0 && batchTasks.value.every(t => !isActive(t))) {
            return batchTasks.value.length;
        }
        // 否则显示第一个非完成的任务
        const firstPending = batchTasks.value.findIndex(t => t.status === 'pending' || t.status === 'uploading');
        if (firstPending !== -1) return firstPending + 1;
        return 1;
    });

    const totalBatchCount = computed(() => batchTasks.value.length);

    // ========== 文件选择 ==========
    const onFileChange = (file) => {
        // 支持多文件：将文件加入 selectedFiles 数组
        if (file.raw) {
            // 避免重复添加
            const exists = selectedFiles.value.some(f => f.name === file.raw.name && f.size === file.raw.size);
            if (!exists) {
                selectedFiles.value.push(file.raw);
            }
        }
        // 更新 fileList 用于显示
        fileList.value = selectedFiles.value.map(f => ({ raw: f, name: f.name, size: f.size }));
    };

    const removeSelectedFile = (index) => {
        selectedFiles.value.splice(index, 1);
        fileList.value = selectedFiles.value.map(f => ({ raw: f, name: f.name, size: f.size }));
    };

    const onSubtitleChange = (file) => {
        subtitleFile.value = file.raw;
        subtitleFileList.value = [file];
    };

    // ========== 分片进度累计计算 ==========
    const updateTotalProgress = () => {
        let total = 0;
        let uploaded = 0;
        for (const t of batchTasks.value) {
            if (t.totalChunks !== undefined && t.totalChunks > 0) {
                total += t.totalChunks;
                uploaded += (t.uploadedChunks || 0);
            }
        }
        uploadChunkProgress.total = total;
        uploadChunkProgress.uploaded = uploaded;
    };

    // ========== 单个文件上传（简单模式） ==========
    const simpleUpload = async (file, taskId) => {
        const formData = new FormData();
        formData.append('file', file);
        if (subtitleFile.value) {
            formData.append('subtitle', subtitleFile.value);
        }
        const url = taskId
            ? '/api/upload?task_id=' + encodeURIComponent(taskId) + '&mode=' + uploadMode.value
            : '/api/upload?mode=' + uploadMode.value;
        const res = await fetch(url, { method: 'POST', body: formData });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || '上传失败');
        return data.task_id;
    };

    // ========== 单个文件上传（分片模式） ==========
    const chunkedUpload = async (file, taskId) => {
        const totalChunks = Math.ceil(file.size / CHUNK_SIZE);
        let uploadId = null;
        let startChunk = 0;

        // 检查是否有断点续传
        const allPending = await uploadDB.getAll();
        const matching = allPending.find(p => p.fileName === file.name && p.fileSize === file.size);
        if (matching) {
            try {
                const statusRes = await fetch('/api/upload/status/' + matching.uploadId);
                if (statusRes.ok) {
                    const statusData = await statusRes.json();
                    if (statusData.status === 'uploading') {
                        uploadId = matching.uploadId;
                        const uploaded = statusData.uploaded_chunks || [];
                        startChunk = uploaded.length > 0 ? Math.max(...uploaded) + 1 : 0;
                        if (startChunk >= totalChunks) startChunk = totalChunks;
                        console.log('[upload] 续传: 从分片 ' + startChunk + '/' + totalChunks + ' 开始');
                    }
                }
            } catch (e) { /* ignore */ }
        }

        if (!uploadId) {
            const initRes = await fetch('/api/upload/init', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ filename: file.name, file_size: file.size, total_chunks: totalChunks, task_id: taskId, mode: uploadMode.value })
            });
            const initData = await initRes.json();
            if (!initRes.ok) throw new Error(initData.detail || '初始化上传失败');
            uploadId = initData.upload_id;
            startChunk = 0;
        }

        // 在 batchTasks 中记录该文件的累计分片信息
        const taskEntry = batchTasks.value.find(t => t.task_id === taskId);
        if (taskEntry) {
            taskEntry.totalChunks = totalChunks;
            taskEntry.uploadedChunks = startChunk;
            taskEntry.uploadId = uploadId;
        }

        await uploadDB.save({ uploadId, fileName: file.name, fileSize: file.size, totalChunks, timestamp: Date.now() });

        updateTotalProgress();

        for (let i = startChunk; i < totalChunks; i++) {
            const start = i * CHUNK_SIZE;
            const end = Math.min(start + CHUNK_SIZE, file.size);
            const chunkBlob = file.slice(start, end);
            const formData = new FormData();
            formData.append('chunk', chunkBlob);

            const chunkRes = await fetch('/api/upload/chunk?upload_id=' + uploadId + '&chunk_index=' + i, { method: 'POST', body: formData });
            if (!chunkRes.ok) {
                const errData = await chunkRes.json().catch(() => ({}));
                throw new Error(errData.detail || '分片 ' + i + ' 上传失败');
            }

            // 更新该任务的已上传分片数
            const entry = batchTasks.value.find(t => t.uploadId === uploadId);
            if (entry) {
                entry.uploadedChunks = i + 1;
            }
            updateTotalProgress();

            await uploadDB.save({ uploadId, fileName: file.name, fileSize: file.size, totalChunks, timestamp: Date.now() });
        }

        const hasSub = !!subtitleFile.value;
        const completeRes = await fetch('/api/upload/complete?upload_id=' + uploadId + '&has_subtitle=' + hasSub, { method: 'POST' });
        const completeData = await completeRes.json();
        if (!completeRes.ok) throw new Error(completeData.detail || '完成上传失败');
        await uploadDB.remove(uploadId);

        // 更新 batchTasks 中的任务 ID 和状态
        const entry = batchTasks.value.find(t => t.uploadId === uploadId);
        if (entry) {
            entry.task_id = completeData.task_id;
            // 服务端已按「停止即止损」丢弃产物：保持显示已取消，不要谎报成排队中；
            // 翻转落位以服务端为准（自动模式 pending；仅上传模式 uploaded 休眠）
            entry.status = completeData.discarded ? 'cancelled'
                : (completeData.status === 'uploaded' ? 'uploaded' : 'pending');
            delete entry.uploadId;
        }

        if (hasSub) {
            const subFormData = new FormData();
            subFormData.append('subtitle', subtitleFile.value);
            const subRes = await fetch('/api/upload/subtitle?task_id=' + completeData.task_id, { method: 'POST', body: subFormData });
            if (!subRes.ok) {
                const errSub = await subRes.json().catch(() => ({}));
                throw new Error(errSub.detail || '字幕上传失败');
            }
        }

        return completeData.task_id;
    };

    // ========== 单个文件上传入口 ==========
    // taskId 为「提交即建记录」时登记的记录号，上传完成后翻转为 pending
    const uploadSingleFile = async (file, taskId) => {
        try {
            if (file.size >= CHUNK_THRESHOLD) {
                await chunkedUpload(file, taskId);
            } else {
                await simpleUpload(file, taskId);
            }

            // 上传完成 → 该条目落位（后端已按上传模式置 pending 或 uploaded）
            const entry = batchTasks.value.find(t => t.task_id === taskId);
            if (entry && entry.status === 'uploading') {
                entry.status = uploadMode.value === 'upload_only' ? 'uploaded' : 'pending';
            }

            // 第一个任务一入队就开始轮询，不等整批上传完——
            // 否则大文件批量上传期间，先入队的任务早已在跑却看不到进度
            startPollingAll();

            return taskId;
        } catch (e) {
            const entry = batchTasks.value.find(t => t.task_id === taskId);
            if (entry && entry.status === 'cancelled') {
                // 用户已停止：后端会拒绝后续分片（409），这是预期结果。
                // 既不能把它显示成"失败"，也不能让它冒泡打断同批其他文件的上传。
                return taskId;
            }
            // 上传失败，标记为 failed
            if (entry) {
                entry.status = 'failed';
                entry.error = e.message;
            }
            throw e;
        }
    };

    // ========== 批量上传入口 ==========
    const uploadVideo = async () => {
        if (!selectedFiles.value.length) {
            window.ElementPlus.ElMessage.warning('请选择至少一个视频文件');
            return;
        }

        // 重置累计进度
        uploadChunkProgress.total = 0;
        uploadChunkProgress.uploaded = 0;

        uploading.value = true;
        isUploadingFlag = true;

        try {
            const files = selectedFiles.value;

            // 提交即定序：按选择顺序登记整批任务，拿到与文件一一对应的 task_id（uploading）
            const regRes = await fetch('/api/upload/register-batch', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ items: files.map(f => ({ filename: f.name, file_size: f.size })), mode: uploadMode.value })
            });
            const regData = await regRes.json();
            if (!regRes.ok) throw new Error(regData.detail || '登记批次失败');

            // 新批次：重置批次列表，保证角标 N 只反映本次提交
            batchTasks.value = [];
            const taskIds = regData.tasks.map(t => t.task_id); // 与 files 同序
            for (let i = 0; i < files.length; i++) {
                batchTasks.value.push({
                    task_id: taskIds[i],
                    filename: files[i].name,
                    status: 'uploading',
                    progress: 0,
                    totalChunks: 0,
                    uploadedChunks: 0
                });
            }

            // 并发控制：每次最多 MAX_CONCURRENT_UPLOADS 个
            const chunks = [];
            for (let i = 0; i < files.length; i += MAX_CONCURRENT_UPLOADS) {
                chunks.push(files.slice(i, i + MAX_CONCURRENT_UPLOADS));
            }

            let completed = 0;
            for (const chunk of chunks) {
                const promises = chunk.map((file, idx) => {
                    const globalIdx = completed + idx;
                    return uploadSingleFile(file, taskIds[globalIdx]);
                });
                await Promise.all(promises);
                completed += chunk.length;
            }

            // 全部上传完成，启动轮询
            if (batchTasks.value.length > 0) {
                // 如果有 pending 任务，启动轮询
                startPollingAll();
            }

            window.ElementPlus.ElMessage.success(uploadMode.value === 'upload_only'
                ? '上传完成：文件已入库，可在「任务历史」勾选后派活'
                : '所有文件上传完成，已加入处理队列');
            await loadPendingUploads();

        } catch (e) {
            window.ElementPlus.ElMessage.error('上传失败: ' + e.message);
        } finally {
            uploading.value = false;
            isUploadingFlag = false;
            // 清空已选文件列表（保留 batchTasks 用于显示）
            selectedFiles.value = [];
            fileList.value = [];
            subtitleFile.value = null;
            subtitleFileList.value = [];
        }
    };

    // ========== 轮询所有任务状态 ==========
    const startPollingAll = () => {
        if (pollingTimer.value) {
            clearInterval(pollingTimer.value);
            pollingTimer.value = null;
        }

        if (batchTasks.value.length === 0) return;

        // 立即执行一次
        pollAllTasks();

        pollingTimer.value = setInterval(() => {
            pollAllTasks();
        }, 1500);
    };

    const pollAllTasks = async () => {
        const tasks = batchTasks.value.filter(t => t.task_id && isActive(t));
        if (tasks.length === 0) {
            // 如果没有活跃任务，检查是否整组落位（休眠/终态都算落位）
            const allDone = batchTasks.value.length > 0 && batchTasks.value.every(t => !isActive(t));
            if ((allDone || batchTasks.value.length === 0) && pollingTimer.value) {
                clearInterval(pollingTimer.value);
                pollingTimer.value = null;
            }
            // 更新 task 为当前 processing 或第一个完成的任务
            updateCurrentTask();
            return;
        }

        for (const t of tasks) {
            try {
                const res = await fetch('/api/tasks/' + t.task_id);
                if (!res.ok) {
                    // 404 = 任务已被删除/后端重启后记录不在了：必须停止跟踪，
                    // 否则这个死 id 会被 1.5 秒一次地永久轮询下去（日志刷屏、白烧 CPU）。
                    if (res.status === 404) {
                        batchTasks.value = batchTasks.value.filter(e => e.task_id !== t.task_id);
                    }
                    continue;
                }
                const data = await res.json();
                // 更新 batchTasks 中的状态
                const entry = batchTasks.value.find(e => e.task_id === t.task_id);
                if (entry) {
                    entry.status = data.status;
                    entry.progress = data.step_progress || data.progress || 0;
                    entry.current_step = data.current_step;
                    entry.error_message = data.error_message;
                }
            } catch (e) {
                console.error('轮询任务失败:', t.task_id, e);
            }
        }

        // 更新当前显示的 task
        updateCurrentTask();

        // 检查是否所有任务都已落位（休眠/终态）
        const allEnded = batchTasks.value.every(t => !isActive(t));
        if (allEnded && pollingTimer.value) {
            clearInterval(pollingTimer.value);
            pollingTimer.value = null;
        }
    };

    const updateCurrentTask = () => {
        // 找到第一个 processing 的任务
        let current = batchTasks.value.find(t => t.status === 'processing');
        if (!current) {
            // 如果没有 processing，找第一个 pending / uploading
            current = batchTasks.value.find(t => t.status === 'pending' || t.status === 'uploading');
        }
        if (!current) {
            // 如果全部落位，找最后一个完成的任务。
            // uploaded（仅上传）不算：它没进过流水线，不该把主页劫持成大卡（走查①：主页不进大卡）
            const completed = batchTasks.value.filter(t => !isActive(t) && t.status !== 'uploaded');
            if (completed.length > 0) {
                current = completed[completed.length - 1];
            }
        }
        if (current && current.task_id) {
            // 从 /api/tasks 获取完整数据并更新 task
            fetch('/api/tasks/' + current.task_id)
                .then(res => {
                    if (res.status === 404) {
                        // 任务已不存在：停止展示，避免对着死 id 一直轮询
                        task.value = null;
                        return null;
                    }
                    return res.ok ? res.json() : null;
                })
                .then(data => {
                    if (data && data.task_id) {
                        task.value = data;
                    }
                })
                .catch(() => {});
        } else if (batchTasks.value.length === 0) {
            task.value = null;
        } else if (batchTasks.value.every(t => t.status === 'uploaded')) {
            // 仅上传批次全员落库：没有"当前任务"可言，退回上传区，不挂一张过期的大卡
            task.value = null;
        }
    };

    // ========== 按执行组拉取整组任务（派活后聚焦、刷新恢复共用） ==========
    const loadRunGroup = async (runGroupId) => {
        const res = await fetch('/api/tasks?run_group_id=' + encodeURIComponent(runGroupId) + '&page_size=1000');
        if (!res.ok) throw new Error('拉取执行组失败');
        const data = await res.json();
        // API 按 created_at 倒序返回；恢复成升序才能与队列处理顺序一致（角标 [n/N] 序号不跳变）
        const tasks = (data.tasks || []).slice().sort((a, b) =>
            (a.created_at || '').localeCompare(b.created_at || ''));
        batchTasks.value = tasks.map(t => ({
            task_id: t.task_id,
            filename: t.original_filename || t.task_id,
            status: t.status || 'pending',
            progress: t.progress || 0,
            current_step: t.current_step || '',
            error_message: t.error_message || null,
            batch_id: t.batch_id || null,
            phase: t.phase || null,
            run_group_id: t.run_group_id || null
        }));
        startPollingAll();
        return batchTasks.value.length;
    };

    // ========== 恢复已有任务（供 app.js 调用） ==========
    const restoreTasksAndPoll = async (tasks) => {
        if (!tasks || tasks.length === 0) return;

        // 刷新恢复必须还原"完整执行组/批次"（含已结束成员），否则角标 N 会随任务完成而缩水。
        // 派活任务凭 run_group_id 拉整组（含已结束成员）；无组号的老任务退回 batch_id；
        // 两者皆无（更老的记录）只还原传入的活跃任务。
        let full = [];
        const covered = new Set();
        const push = (t) => {
            if (t && t.task_id && !covered.has(t.task_id)) {
                full.push(t);
                covered.add(t.task_id);
            }
        };

        const groupIds = [...new Set(tasks.map(t => t.run_group_id).filter(Boolean))];
        for (const gid of groupIds) {
            try {
                const res = await fetch('/api/tasks?run_group_id=' + encodeURIComponent(gid) + '&page_size=1000');
                if (res.ok) {
                    const data = await res.json();
                    (data.tasks || []).forEach(push);
                }
            } catch (e) { /* 单组拉取失败不影响其余 */ }
        }

        const remaining = tasks.filter(t => !covered.has(t.task_id));
        const batchIds = [...new Set(remaining.map(t => t.batch_id).filter(Boolean))];
        let batchFetched = false;
        for (const bid of batchIds) {
            try {
                const res = await fetch('/api/tasks?batch_id=' + encodeURIComponent(bid) + '&page_size=1000');
                if (res.ok) {
                    batchFetched = true;
                    const data = await res.json();
                    (data.tasks || []).forEach(push);
                }
            } catch (e) { /* 单批拉取失败不影响其余批次 */ }
        }
        if (!batchFetched) {
            remaining.forEach(push); // 旧记录无 batch_id，退化为只还原传入的活跃任务
        }

        // API 按 created_at 倒序返回；恢复成升序才能与队列处理顺序一致，
        // 否则刷新后 badge [n/N] 的序号会跳变
        full = full.slice().sort((a, b) =>
            (a.created_at || '').localeCompare(b.created_at || ''));

        const existingIds = new Set();
        batchTasks.value = [];
        for (const t of full) {
            if (t.task_id && !existingIds.has(t.task_id)) {
                batchTasks.value.push({
                    task_id: t.task_id,
                    filename: t.original_filename || t.task_id,
                    status: t.status || 'pending',
                    progress: t.progress || 0,
                    current_step: t.current_step || '',
                    error_message: t.error_message || null,
                    batch_id: t.batch_id || null,
                    phase: t.phase || null,
                    run_group_id: t.run_group_id || null
                });
                existingIds.add(t.task_id);
            }
        }

        if (batchTasks.value.length > 0) {
            // 启动轮询
            startPollingAll();
            // 切换到主标签
            // activeTab 由 app.js 控制，这里不直接操作
            window.ElementPlus.ElMessage.info('已恢复 ' + batchTasks.value.length + ' 个任务');
        }
    };

    // ========== 取消挂起上传 ==========
    const cancelPendingUpload = async (uploadId) => {
        await uploadDB.remove(uploadId);
        await loadPendingUploads();
    };

    const loadPendingUploads = async () => {
        const all = await uploadDB.getAll();
        pendingUploads.value = all.map(p => ({ uploadId: p.uploadId, fileName: p.fileName, fileSize: p.fileSize }));
    };

    const handleBeforeUnload = (e) => {
        if (isUploadingFlag) {
            e.preventDefault();
            e.returnValue = '视频正在上传中，离开可能导致上传中断。是否继续？';
        }
    };

    // ========== 清理轮询 ==========
    const clearPolling = () => {
        if (pollingTimer.value) {
            clearInterval(pollingTimer.value);
            pollingTimer.value = null;
        }
    };

    // ========== 停止批次内单个任务（主页卡片 / 批次弹窗共用） ==========
    const stopBatchTask = async (taskId) => {
        try {
            const res = await fetch('/api/tasks/' + taskId + '/cancel', { method: 'POST' });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || '停止失败');
            const entry = batchTasks.value.find(t => t.task_id === taskId);
            if (entry) {
                entry.status = 'cancelled';
                entry.current_step = '已取消';
            }
            updateCurrentTask();
            window.ElementPlus.ElMessage.success('已停止该任务');
        } catch (e) {
            window.ElementPlus.ElMessage.error('停止失败: ' + e.message);
        }
    };

    return {
        // 状态
        fileList,
        selectedFiles,
        uploading,
        uploadChunkProgress,
        pendingUploads,
        advancedCollapsed,
        subtitleFile,
        subtitleFileList,
        batchTasks,
        batchDialogVisible,
        currentBatchIndex,
        totalBatchCount,
        uploadMode,

        // 方法
        onFileChange,
        removeSelectedFile,
        onSubtitleChange,
        uploadVideo,
        cancelPendingUpload,
        loadPendingUploads,
        handleBeforeUnload,
        restoreTasksAndPoll,
        loadRunGroup,
        startPollingAll,
        clearPolling,
        stopBatchTask
    };
}