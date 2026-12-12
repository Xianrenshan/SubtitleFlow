/**
 * useCover.js - 封面补传业务 Composable
 * 契约见 docs/cover-upload-plan.md：先预览后落库；未匹配封面进池子，可下载/手动绑定。
 * 封面与任务状态机解耦：这里只读写 cover_path，不碰任何阶段状态。
 */
const { ref, computed } = window.Vue;

export function useCover(fetchHistory) {
    const coverDialogVisible = ref(false);
    const coverUploadList = ref([]);
    const coverMatchResult = ref(null);   // {batch_id, items, unmatched}
    const coverChecked = ref([]);         // 勾选的行下标（items 内）
    const coverUploading = ref(false);
    const coverConfirming = ref(false);
    const pendingCovers = ref([]);
    const coverTaskOptions = ref([]);     // 全量任务，供未匹配封面手动绑定
    const pendingBindTarget = ref({});    // { 封面名: task_id }

    const coverCheckedCount = computed(() => coverChecked.value.length);

    // 依据列的文案：ID 命中 / 同名 / 相似 93%
    const coverMethodText = (item) => {
        if (item.method === 'video_id') return 'ID 命中';
        if (item.method === 'same_name') return '同名';
        return '相似 ' + Math.round((item.score || 0) * 100) + '%';
    };

    const toggleCoverCheck = (idx, checked) => {
        if (checked) {
            if (!coverChecked.value.includes(idx)) coverChecked.value = coverChecked.value.concat(idx);
        } else {
            coverChecked.value = coverChecked.value.filter(i => i !== idx);
        }
    };

    const fetchPendingCovers = async () => {
        try {
            const res = await fetch('/api/covers/pending');
            const data = await res.json();
            if (res.ok) pendingCovers.value = data.covers || [];
        } catch (e) {
            console.error('获取未匹配封面失败', e);
        }
    };

    // 手动绑定的候选任务：另拉全量，不依赖历史页当前筛选
    const fetchCoverTaskOptions = async () => {
        try {
            const res = await fetch('/api/tasks?page=1&page_size=1000');
            const data = await res.json();
            if (res.ok) coverTaskOptions.value = data.tasks || [];
        } catch (e) {
            console.error('获取任务列表失败', e);
        }
    };

    const openCoverDialog = () => {
        coverDialogVisible.value = true;
        coverUploadList.value = [];
        coverMatchResult.value = null;
        coverChecked.value = [];
        fetchPendingCovers();
        fetchCoverTaskOptions();
    };

    const uploadCovers = async () => {
        const files = coverUploadList.value.map(f => f.raw).filter(Boolean);
        if (files.length === 0) {
            window.ElementPlus.ElMessage.warning('请先选择封面图片');
            return;
        }
        coverUploading.value = true;
        try {
            const form = new FormData();
            files.forEach(f => form.append('files', f));
            const res = await fetch('/api/covers/upload', { method: 'POST', body: form });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || '上传失败');
            coverMatchResult.value = data;
            // ID 命中与同名默认勾选；相似度要用户自己看一眼再勾
            coverChecked.value = (data.items || [])
                .map((item, idx) => (item.method === 'video_id' || item.method === 'same_name') ? idx : -1)
                .filter(idx => idx >= 0);
        } catch (e) {
            window.ElementPlus.ElMessage.error('封面匹配失败: ' + e.message);
        } finally {
            coverUploading.value = false;
        }
    };

    const confirmCovers = async () => {
        const result = coverMatchResult.value;
        if (!result) return;
        const bindings = coverChecked.value
            .map(idx => result.items[idx])
            .filter(Boolean)
            .map(item => ({ stored_name: item.stored_name, task_id: item.task_id }));
        coverConfirming.value = true;
        try {
            const res = await fetch('/api/covers/confirm', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ batch_id: result.batch_id, bindings, unmatched_action: 'keep' })
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || '确认失败');
            const keptCount = (data.kept || []).length;
            window.ElementPlus.ElMessage.success(
                '已绑定 ' + data.bound.length + ' 张封面'
                + (keptCount > 0 ? '，' + keptCount + ' 张未匹配封面已存入池子' : ''));
            coverDialogVisible.value = false;
            coverMatchResult.value = null;
            coverChecked.value = [];
            coverUploadList.value = [];
            await fetchPendingCovers();
            fetchHistory();
        } catch (e) {
            window.ElementPlus.ElMessage.error('确认失败: ' + e.message);
        } finally {
            coverConfirming.value = false;
        }
    };

    const bindPendingCover = async (name) => {
        const taskId = pendingBindTarget.value[name];
        if (!taskId) {
            window.ElementPlus.ElMessage.warning('请先选择要绑定的视频');
            return;
        }
        try {
            const res = await fetch('/api/covers/pending/bind', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ name, task_id: taskId })
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || '绑定失败');
            pendingBindTarget.value[name] = '';
            window.ElementPlus.ElMessage.success('已绑定封面');
            await fetchPendingCovers();
            fetchHistory();
        } catch (e) {
            window.ElementPlus.ElMessage.error('绑定失败: ' + e.message);
        }
    };

    const deletePendingCover = async (name) => {
        try {
            const res = await fetch('/api/covers/pending/' + encodeURIComponent(name), { method: 'DELETE' });
            if (!res.ok) {
                const err = await res.json();
                throw new Error(err.detail || '删除失败');
            }
            await fetchPendingCovers();
            window.ElementPlus.ElMessage.success('已删除');
        } catch (e) {
            window.ElementPlus.ElMessage.error('删除失败: ' + e.message);
        }
    };

    const downloadPendingCover = (name) => {
        window.open('/api/covers/pending/' + encodeURIComponent(name) + '/download', '_blank');
    };

    return {
        coverDialogVisible,
        coverUploadList,
        coverMatchResult,
        coverChecked,
        coverCheckedCount,
        coverUploading,
        coverConfirming,
        pendingCovers,
        coverTaskOptions,
        pendingBindTarget,
        coverMethodText,
        toggleCoverCheck,
        openCoverDialog,
        uploadCovers,
        confirmCovers,
        fetchPendingCovers,
        fetchCoverTaskOptions,
        bindPendingCover,
        deletePendingCover,
        downloadPendingCover
    };
}
