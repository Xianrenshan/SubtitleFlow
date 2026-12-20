/**
 * useHistory.js - 历史记录查询与重试管理 Composable
 */
const { ref, reactive, computed } = window.Vue;

export function useHistory() {
    const historyTasks = ref([]);
    const historyFilter = reactive({ status: '', search: '' });
    // 归档 tab：false=活跃（默认，不含已归档）/ true=已归档；切换时带 archived=1/0 重新拉列表
    const currentArchived = ref(false);
    // 勾选派活：选中任务 id 集合；活跃态（uploading/pending/processing）不可勾（契约「阶段派活」）
    const selectedIds = ref([]);
    let debounceTimer = null;

    // 判断"还在跑"只看活跃三态，与 useUpload/app.js 同一口径，不枚举终态清单
    const isActiveStatus = (s) => ['uploading', 'pending', 'processing'].includes(s);

    const toggleSelect = (item, checked) => {
        if (checked) {
            if (!selectedIds.value.includes(item.task_id)) selectedIds.value.push(item.task_id);
        } else {
            selectedIds.value = selectedIds.value.filter(id => id !== item.task_id);
        }
    };

    const isAllSelected = computed(() => {
        const selectable = historyTasks.value.filter(t => !isActiveStatus(t.status));
        return selectable.length > 0 && selectable.every(t => selectedIds.value.includes(t.task_id));
    });

    const toggleSelectAll = (checked) => {
        selectedIds.value = checked
            ? historyTasks.value.filter(t => !isActiveStatus(t.status)).map(t => t.task_id)
            : [];
    };

    const clearSelection = () => { selectedIds.value = []; };

    // 勾选中状态为 success 的任务（保持勾选顺序），批量发布入口只对它们可用
    const selectedSuccessTasks = computed(() => {
        const byId = new Map(historyTasks.value.map(t => [t.task_id, t]));
        return selectedIds.value.map(id => byId.get(id)).filter(t => t && t.status === 'success');
    });

    const onSearchInput = () => {
        if (debounceTimer) clearTimeout(debounceTimer);
        debounceTimer = setTimeout(() => { fetchHistory(); }, 500);
    };

    const filteredHistoryTasks = computed(() => {
        return historyTasks.value;
    });

    const fetchHistory = async () => {
        try {
            const params = new URLSearchParams();
            if (historyFilter.status) params.append('status', historyFilter.status);
            if (historyFilter.search) params.append('search', historyFilter.search);
            params.append('archived', currentArchived.value ? '1' : '0');
            params.append('page', '1');
            params.append('page_size', '1000');
            const res = await fetch('/api/tasks?' + params.toString());
            const data = await res.json();
            if (res.ok) {
                historyTasks.value = (data.tasks || []).map(item => ({
                    ...item,
                    showCrops: false,
                    cropsLoaded: false,
                    crops: []
                }));
                // 勾选只保留仍存在且仍可派活的任务：派活后任务翻活跃/消失时自动出清
                const valid = new Set(historyTasks.value.filter(t => !isActiveStatus(t.status)).map(t => t.task_id));
                selectedIds.value = selectedIds.value.filter(id => valid.has(id));
            }
        } catch (e) {
            window.ElementPlus.ElMessage.error('获取历史失败: ' + e.message);
        }
    };

    // 切换「活跃 / 已归档」：状态筛选与勾选一并重置，避免旧条件把新 tab 过滤成空
    const switchArchived = () => {
        historyFilter.status = '';
        clearSelection();
        fetchHistory();
    };

    const archiveTask = async (taskId) => {
        try {
            const res = await fetch('/api/tasks/' + taskId + '/archive', { method: 'POST' });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(data.detail || '归档失败');
            fetchHistory();
            window.ElementPlus.ElMessage.success('已归档，产物已移到 output_archive');
        } catch (e) {
            window.ElementPlus.ElMessage.error('归档失败: ' + e.message);
        }
    };

    const unarchiveTask = async (taskId) => {
        try {
            const res = await fetch('/api/tasks/' + taskId + '/unarchive', { method: 'POST' });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(data.detail || '恢复失败');
            fetchHistory();
            window.ElementPlus.ElMessage.success('已恢复，产物目录: ' + (data.artifact_dir || taskId));
        } catch (e) {
            window.ElementPlus.ElMessage.error('恢复失败: ' + e.message);
        }
    };

    const deleteTask = async (taskId) => { 
        try { 
            const res = await fetch('/api/tasks/' + taskId, { method: 'DELETE' }); 
            if (res.ok) { 
                fetchHistory(); 
                window.ElementPlus.ElMessage.success('删除成功'); 
            } else throw new Error('删除失败'); 
        } catch (e) { 
            window.ElementPlus.ElMessage.error('删除失败: ' + e.message); 
        } 
    };

    const cleanupCompleted = async () => { 
        try { 
            const res = await fetch('/api/tasks/cleanup', { method: 'POST' }); 
            if (res.ok) { 
                fetchHistory(); 
                window.ElementPlus.ElMessage.success('清理完成'); 
            } else throw new Error('清理失败'); 
        } catch (e) { 
            window.ElementPlus.ElMessage.error('清理失败: ' + e.message); 
        } 
    };

    const downloadHistoryFile = (taskId, type) => { 
        window.open('/api/download/' + taskId + '/' + type, '_blank'); 
    };

    const toggleCrops = async (item) => {
        item.showCrops = !item.showCrops;
        if (item.showCrops && !item.cropsLoaded) {
            try {
                const res = await fetch('/api/tasks/' + item.task_id + '/crops');
                const data = await res.json();
                if (res.ok) { 
                    item.crops = data.crops || []; 
                    item.cropsLoaded = true; 
                }
            } catch (e) { 
                window.ElementPlus.ElMessage.error('获取裁剪记录失败: ' + e.message); 
            }
        }
    };

    const downloadCropFile = (cropId) => { 
        window.open('/api/download/crop/' + cropId, '_blank'); 
    };

    const stopTask = async (taskId) => {
        try {
            const res = await fetch('/api/tasks/' + taskId + '/cancel', { method: 'POST' });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || '停止失败');
            fetchHistory();
            window.ElementPlus.ElMessage.success('已停止');
        } catch (e) {
            window.ElementPlus.ElMessage.error('停止失败: ' + e.message);
        }
    };

    const reprocessTask = async (taskId) => {
        try {
            const res = await fetch('/api/tasks/' + taskId + '/reprocess', { method: 'POST' });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || '重新制作失败');
            fetchHistory();
            window.ElementPlus.ElMessage.success('已清空旧产物，重新排队处理');
        } catch (e) {
            window.ElementPlus.ElMessage.error('重新制作失败: ' + e.message);
        }
    };

    return {
        historyTasks,
        historyFilter,
        currentArchived,
        selectedIds,
        isActiveStatus,
        toggleSelect,
        isAllSelected,
        toggleSelectAll,
        clearSelection,
        selectedSuccessTasks,
        onSearchInput,
        filteredHistoryTasks,
        fetchHistory,
        switchArchived,
        archiveTask,
        unarchiveTask,
        deleteTask,
        cleanupCompleted,
        downloadHistoryFile,
        toggleCrops,
        downloadCropFile,
        stopTask,
        reprocessTask
    };
}