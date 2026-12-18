"""发布（B站投稿）相关模块。

- `draft.py`：读取/校验 `_publish.json` 的纯函数（P0）
- `client.py`：B站 HTTP 封装（Cookie、错误码分流、分片上传）（P1）
- `service.py`：上传 → 投稿的后台编排与进度回写（P1）

定时与合集留到 P2，见 docs/bilibili-upload-plan.md 第 4 节。
"""
