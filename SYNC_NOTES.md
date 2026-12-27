# iGPSPORT → Intervals.icu 自动同步（改版）

改自 [Liki4/igpsport_to_intervals_icu](https://github.com/Liki4/igpsport_to_intervals_icu)，主要修了：

| 改动 | 说明 |
| --- | --- |
| 分页拉取 | 最多 `MAX_PAGES` 页（默认 10 页 × 20 条），并按 `SINCE_DAYS`（默认 60 天）截断 |
| `external_id` | 上传时带 `external_id=igpsport_<ride_id>`，缓存丢了也不会重复入库 |
| 409 去重 | Intervals 返回 409 视为已存在，写入缓存 |
| 原始标题 | 直接用 iGPSPORT 的 `title`，不再拼时间戳 |
| 非骑行过滤 | 只传 `exerciseType=0`（骑行类）；跑步等跳过 |
| 手动触发 | `workflow_dispatch` 可随时点 Run workflow |
| 干跑模式 | 本地 `DRY_RUN=1` 只打印不上传 |

## 部署步骤

1. 在 GitHub 上 Fork `Liki4/igpsport_to_intervals_icu`。
2. 把你 Fork 仓库里的 `igp_to_intervals.py` 替换成这里的 `igp_to_intervals.py`，把 `.github/workflows/sync.yml` 替换成这里的 `sync.yml`（可把本 README 一起放进仓库）。
3. 仓库 **Settings → Secrets and variables → Actions** 新增：
   - `IGPSPORT_USERNAME`：迹驰登录账号（手机号）
   - `IGPSPORT_PASSWORD`：迹驰密码
   - `INTERVALS_ATHLETE_ID`：Intervals 设置页最下方的运动员 ID，形如 `i548189`
   - `INTERVALS_API_KEY`：Intervals 设置页 **Developer** 里生成的 API Key
   - （可选）`IGPSPORT_TOKEN`：若 OAuth 密码登录报 `Password error`/`invalid_grant`，用本地 `config.json` 里的 `token` 顶上；过期后会自动回退账号密码
4. 仓库 **Actions** 里启用 workflow，点 **Run workflow** 手动跑一次验证。
5. 之后每 4 小时（`0 */4 * * *`，GitHub 定时任务高峰可能延迟几分钟到十几分钟）自动同步。
6. 验证：Intervals.icu 日历里应出现活动，名称与迹驰一致，且没有重复。

## 本地干跑

```bash
pip install requests
export IGPSPORT_USERNAME=xxx IGPSPORT_PASSWORD=xxx
export INTERVALS_ATHLETE_ID=iXXXX INTERVALS_API_KEY=xxx
export DRY_RUN=1 CACHE_IN_CWD=0   # 不上传，缓存放 ~/.igp_to_intervals_cache.json
python igp_to_intervals.py
```

## 安全与风控提示

- 账号密码与 API Key 只放 GitHub Secrets，不要写进仓库文件。
- OAuth 用的是手机 App 的客户端凭证（逆向所得），iGPSPORT 升级 App/风控策略变化时可能失效；届时切 `IGPSPORT_TOKEN` 或排查报错。
- 失败时 Actions 会标红，可到 Run 日志看是哪一步（登录 / 列表 / 取 FIT 地址 / 下载 / 上传）。
- 若之前已用 Strava 中转导入过同一条骑行，Intervals 会出现两条；到 Intervals 日历里删掉其中一条即可（新上传的带 `external_id=igpsport_*`）。
