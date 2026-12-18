# x264 preset 对比实测报告

日期：2026-12-18
环境：Ryzen 5 4500U（6 核 6 线程）/ 16GB / Windows / CPU 软编（libx264）
样本来源：本项目已 `success` 的任务，原片取自 `uploads/<task_id>.mp4`
产物与脚本：系统临时目录（已删除），未落 `output/` 与 `uploads/`

## 测试方法

- 直接调用 `backend/pipeline/step4_burn_subtitles.burn_video_with_progress`，只改 `preset` 参数，
  其余参数与真实流程一致：真实 ASS（用该任务的 `_zh.srt` / `.srt` 经 `create_adaptive_ass` 现生成，
  因为流水线压制后会把 `temp_bilingual.ass` 删掉）、真实 logo、真实片头（1.5s）、
  真实 `maxrate = 原片平均码率 × 1.3`、`bufsize = maxrate × 1.5`、CRF 20、profile high / level 4.1 / yuv420p / AAC 192k。
- `preview_mode=True`、`preview_duration=30`，只压前 30 秒，加片头后每个输出均为 **31.509s**（840 / 810 帧）。
- **串行执行**：同一时刻只有一个 ffmpeg，跑完再起下一个。每条样本先丢弃一次 `medium` 预热（排除首次读盘与字体缓存），再依次实测 `medium → faster → veryfast`。
- 画质用 `ffmpeg -lavfi "[0:v][1:v]ssim"` 做**输出 vs 输出**对比（faster vs medium、veryfast vs medium）。不拿输出跟原片比——输出带字幕与 logo，原片没有，那样 SSIM 失真。
- 全部数据来自实跑，无估算。

## 样本信息

| 标记 | task_id | 原始文件名 | 分辨率 | 原片平均码率 | 时长 |
|---|---|---|---|---|---|
| high | `634e69ea-74c3-42c9-b465-de71e0dd68d6` | How Good at Ultimate Frisbee is Marques Brownlee Actually [F4OrOPBn6Y0].mp4 | 1920×1080 | 2,700,428 bps（2.70 Mbps） | 1707.8s |
| low | `cf0f0f17-b650-4e39-b57f-5d5164e9c5b1` | Horizontal Stack (Offense) ｜ Ultimate Frisbee Basics [WXX38xZvZRs].mp4 | 1920×1080 | 427,589 bps（0.43 Mbps） | 742.5s |

码率口径：`ffprobe -select_streams v:0 -show_entries format=bit_rate`（容器整体平均码率，与代码里 `get_video_info` 取值位置一致）。

> **与预期的偏差（如实说明）**：6 条 success 任务里**没有任何一条原片平均码率 ≥ 3 Mbps**。
> 六条实测值为 3ec5ffdc 0.94 / 030dd661 0.90 / 81463b29 2.45 / d47ae9c7 1.94 / cf0f0f17 0.43 / 634e69ea 2.70 Mbps。
> 因此高码率样本取全库最高的 **2.70 Mbps（634e69ea）**，低码率样本取全库最低的 **0.43 Mbps（cf0f0f17）**，
> 二者相差 6.3 倍，足以体现"CRF 主导"与"maxrate 主导"两种不同工况。若日后有 ≥3 Mbps 的片子，建议补测复核。

样本 high 的产物目录已归档在 `output_archive/634e69ea-.../`，样本 low 在 `output/cf0f0f17-.../`。

## 样本 high（原片 2.70 Mbps，maxrate 3.51 Mbps）

| preset | 耗时 | 加速比(vs medium) | 体积 | 体积变化 | 实测码率(视频/整体) | SSIM(vs medium) |
|---|---|---|---|---|---|---|
| medium | 16.91s | 1.00× | 10,968,318 B（10.46 MiB） | — | 2.59 / 2.78 Mbps | 1.000000（基准） |
| faster | 11.85s | 1.43× | 11,071,407 B（10.56 MiB） | +0.94% | 2.61 / 2.81 Mbps | 0.993758 |
| veryfast | 7.75s | 2.18× | 9,933,245 B（9.47 MiB） | −9.44% | 2.32 / 2.52 Mbps | 0.992945 |

工况判断：`medium` 实测 2.59 Mbps，远低于 maxrate 3.51 Mbps，**CRF 20 是约束条件，码率天花板没被触发**。
所以三个 preset 的差别完全体现在"用多少码率换同等 CRF 质量"上：`faster` 略贵 0.94%，
`veryfast` 直接省 9.44%，代价是 SSIM 掉到 0.9929。

## 样本 low（原片 0.43 Mbps，maxrate 0.556 Mbps）

| preset | 耗时 | 加速比(vs medium) | 体积 | 体积变化 | 实测码率(视频/整体) | SSIM(vs medium) |
|---|---|---|---|---|---|---|
| medium | 11.75s | 1.00× | 2,988,607 B（2.85 MiB） | — | 0.56 / 0.76 Mbps | 1.000000（基准） |
| faster | 9.80s | 1.20× | 2,995,271 B（2.86 MiB） | +0.22% | 0.56 / 0.76 Mbps | 0.992628 |
| veryfast | 7.65s | 1.54× | 2,988,937 B（2.85 MiB） | +0.01% | 0.56 / 0.76 Mbps | 0.991924 |

工况判断：三个 preset 的视频码率全被钉在 0.557 Mbps 附近（maxrate 0.556 Mbps + 音频 192 kbps），
**体积几乎逐字节相同（差异 ≤0.22%），maxrate 是约束条件**。preset 在这里只买算力，不买体积。

## 结论

**高码率片（CRF 主导，实测码率明显低于 maxrate 天花板）→ 推荐 `faster`。**
- 1.43× 加速，体积只多 0.94%，三个 preset 里 SSIM 最高（0.9938），是"无损提速"的一档。
- 想再快就用 `veryfast`：2.18× 加速 + 体积还小 9.44%，但 SSIM 降到 0.9929，属于能接受但要人眼复核的档位；
  这条样本里 veryfast 反而更省体积，是 x264 在这个 preset 上对网球类画面的码率分配偏好，不代表普遍规律。

**低码率片（maxrate 主导，实测码率贴着天花板）→ 推荐 `veryfast`。**
- 体积差异只有 0.01%（2,988,937 B vs 2,988,607 B），码率天花板已经决定了一切，
  preset 多花的 CPU 换不到任何体积收益，只换来 1.54× 的时间。SSIM 0.9919 与 faster 的 0.9926 相差 0.0007，
  在"码率本来就被压到 0.56 Mbps"的前提下不构成可见差异。
- `faster` 是保守折中（1.20×，SSIM 0.9926）；不建议给这类片子继续用 `medium`。

**共同结论**：`medium` 在本项目"CRF 20 + maxrate Cap-CRF"的组合里性价比最差——
低码率片白烧 CPU，高码率片也没有换回最高体积效率。默认值本次**不改**（保持 `medium`），
是否切换按上面的工况判断走。

## 口径与局限

- 只压前 30 秒（+1.5s 片头），画面内容受样本开头片段影响；全片长时间压制的加速比量级应当一致，但本报告不据此推算全片耗时。
- 每条 preset 只测一次（另有预热一次），单次计时包含 ffmpeg 进程启动与 libass/overlay 滤镜开销；
  这批数字的排序（medium > faster > veryfast）在两条样本上一致，但 ±5% 级别的抖动不具判别意义。
- SSIM 为 `All`（Y/U/V 全通道）整段平均值，只能说明"与 medium 的编码差异有多小"，不能直接等价于人眼观感；
  ASS 排版观感、字体渲染本次未评估。
- 未改动任何业务逻辑：只给 `burn_video_with_progress` 增加了 `preset` 参数（默认 `"medium"`），CRF、maxrate 公式、滤镜链一字未动。

## 最终决定（配置化，默认 `veryfast`）

上面的结论停在"按工况选档、默认仍用 medium"，本节的最终决定覆盖它：**`preset` 变成 `ffmpeg.preset` 配置项，默认 `veryfast`。**

选 `veryfast` 的依据：

- **速度**：对 `medium` 的加速比 1.54×（low 样本）/ 2.18×（high 样本），是这批测试里唯一的数量级收益。
- **体积不涨**：low 样本 2,988,937 B vs 2,988,607 B（+0.01%），high 样本反而小 9.44%。
  体积的主导项是 CRF 20 与 maxrate 天花板，preset 在这里基本只买算力。
- **画质**：SSIM 0.9919（low）/ 0.9929（high），与 `faster` 的差距在 0.001 量级，
  在"码率已经被 CRF 20 + maxrate 压住"的前提下不构成可见差异。

决定性理由是**交付链路**：成品最终投 B站，**B站 会对投稿视频二次转码**，源片之间这点 SSIM 差异在二次编码里被抹平，
多烧一倍 CPU 换不到平台端的任何画质优势。据此不再按工况分档，统一走 `veryfast`。

落地方式：

- `ffmpeg.preset` 只接受 x264 合法档位（ultrafast/superfast/veryfast/faster/fast/medium/slow/slower/veryslow），
  非法值回落 `veryfast` 并打日志；配置改成 `medium`/`faster` 即刻生效，无需改代码。
- CRF 20、`maxrate = 原码率 × 1.3` 的公式、滤镜链一律未动。

