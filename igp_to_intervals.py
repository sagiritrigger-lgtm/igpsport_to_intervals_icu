#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
iGPSPORT (迹驰) -> Intervals.icu 自动同步（GitHub Actions 版，改自 Liki4/igpsport_to_intervals_icu）

相对原版的改动：
  1. 分页拉取：不再只看第 1 页 20 条，按 MAX_PAGES 翻页，并可用 SINCE_DAYS 只处理最近 N 天。
  2. 上传时带 external_id = ride_id：即使缓存丢失/清空，Intervals 侧也能识别同一条活动，不会重复入库。
  3. 标题直接用原始 title，不再拼时间戳。
  4. 409 Conflict 视为已存在：成功并记入缓存。
  5. 可选 SYNC_SPORTS=1 时按 iGPSPORT exerciseType 跳过非骑行记录（默认只同步骑行）。

环境变量（在 Fork 仓库 Settings -> Secrets and variables -> Actions 配置）：
  IGPSPORT_USERNAME / IGPSPORT_PASSWORD / INTERVALS_ATHLETE_ID / INTERVALS_API_KEY
可选：
  SINCE_DAYS  只处理最近 N 天（默认 60）
  MAX_PAGES   最多翻多少页（默认 10，每页 20 条）
  DRY_RUN=1   只打印不上传（本地调试用）

依赖：pip install requests

风控兼容（可选）：如果 OAuth 密码登录报 Password error / invalid_grant，可改用网页端登录拿到的 token：
  export IGPSPORT_TOKEN="<access_token>"   # 运行 python../igs_client.py --list 后从 ~/.igsport/config.json 取
本脚本会优先用 IGPSPORT_TOKEN；该 token 过期后再回退到账号密码登录。
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# GitHub Actions 上把缓存写到工作目录（配合 actions/cache 恢复/保存）
if os.getenv("GITHUB_ACTIONS") or os.getenv("CACHE_IN_CWD"):
    CACHE_FILE = Path(".") / ".igp_to_intervals_cache.json"
else:
    CACHE_FILE = Path.home() / ".igp_to_intervals_cache.json"

OAUTH_URL = "https://oauth.zh.igpsport.com/connect/token"
OAUTH_CLIENT_ID = "qiwu.mobile"
OAUTH_CLIENT_SECRET = "0d9b5544-6871-2999-13a9-59198788054b"  # App 级公开凭证，非原版私自生成
API_BASE = "https://prod.zh.igpsport.com/service/web-gateway/web-analyze/activity"
QUERY_URL = API_BASE + "/queryMyActivity"
DOWNLOAD_URL = API_BASE + "/getDownloadUrl/{ride_id}"
INTERVALS_UPLOAD = "https://intervals.icu/api/v1/athlete/{athlete}/activities"

# iGPSPORT exerciseType：0 = 户外骑行/室内骑行等骑行类，其他值（跑步等）不同步
RIDE_TYPES = {0}


class SyncError(RuntimeError):
    pass


class IGPToIntervalsSync:
    def __init__(self) -> None:
        self.igp_user = os.getenv("IGPSPORT_USERNAME", "").strip()
        self.igp_pass = os.getenv("IGPSPORT_PASSWORD", "")
        self.intervals_id = (os.getenv("INTERVALS_ATHLETE_ID", "").strip() or "0").lstrip("i")
        self.intervals_key = (os.getenv("INTERVALS_API_KEY", "") or os.getenv("INTERVALS_KEY", "")).strip()
        self.since_days = int(os.getenv("SINCE_DAYS", "60") or "60")
        self.max_pages = int(os.getenv("MAX_PAGES", "10") or "10")
        self.dry_run = os.getenv("DRY_RUN", "") not in ("", "0", "false", "False")
        self._validate_env()
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "igp-to-intervals/1.0"})
        self.access_token: str | None = None
        self.cache: set[str] = self._load_cache()

    # ------------------------------------------------------------ 基础
    def _validate_env(self) -> None:
        missing = [k for k, v in (
            ("IGPSPORT_USERNAME", self.igp_user),
            ("IGPSPORT_PASSWORD", self.igp_pass),
            ("INTERVALS_API_KEY", self.intervals_key),
        ) if not v]
        if missing:
            raise SyncError("缺少环境变量: " + ", ".join(missing))

    def _load_cache(self) -> set[str]:
        if CACHE_FILE.exists():
            try:
                return {str(x) for x in json.loads(CACHE_FILE.read_text("utf-8"))}
            except Exception as e:  # noqa: BLE001
                print(f"[warn] 缓存读取失败，忽略: {e}")
        return set()

    def _save_cache(self) -> None:
        try:
            CACHE_FILE.write_text(json.dumps(sorted(self.cache)), "utf-8")
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 缓存写入失败: {e}")

    # ------------------------------------------------------------ iGPSPORT
    def login(self) -> None:
        preset = os.getenv("IGPSPORT_TOKEN", "").strip()
        if preset:
            self.access_token = preset
            print("使用环境变量提供的 IGPSPORT_TOKEN")
            return
        print("登录 iGPSPORT OAuth...")
        payload = {
            "grant_type": "password",
            "username": self.igp_user,
            "password": self.igp_pass,
            "scope": "openid offline_access mobile.api user.api device.api activity.api IdentityServerApi",
        }
        r = self.session.post(
            OAUTH_URL, auth=(OAUTH_CLIENT_ID, OAUTH_CLIENT_SECRET), data=payload, timeout=30
        )
        if r.status_code != 200:
            raise SyncError(f"iGPSPORT 登录失败 HTTP {r.status_code}: {r.text[:200]}")
        token = r.json().get("access_token")
        if not token:
            raise SyncError("iGPSPORT 登录响应缺少 access_token")
        self.access_token = token
        print("OAuth 登录成功")

    def _auth_headers(self) -> dict:
        return {"Authorization": f"Bearer {self.access_token}", "Content-Type": "application/json"}

    def fetch_activities(self) -> list[dict]:
        """按页拉取最近 max_pages 页，按日期倒序，并过滤 SINCE_DAYS 之前和未上传过的缓存项由调用方处理。"""
        cutoff = (datetime.now() - timedelta(days=self.since_days)).strftime("%Y.%m.%d")
        out: list[dict] = []
        total_pages = 1
        for page in range(1, self.max_pages + 1):
            params = {
                "reqType": 1, "sportType": 0, "pageNo": page, "pageSize": 20,
                "sort": 1, "title": "",
            }
            r = self.session.get(QUERY_URL, headers=self._auth_headers(), params=params, timeout=30)
            if r.status_code != 200:
                raise SyncError(f"获取活动列表失败 HTTP {r.status_code}: {r.text[:200]}")
            res = r.json()
            if res.get("code") != 0 or "data" not in res:
                raise SyncError(f"获取活动列表失败: {res.get('message')}")
            data = res["data"]
            rows = data.get("rows") or []
            total_pages = int(data.get("totalPage") or page)
            out.extend(rows)
            if page >= total_pages or not rows:
                break
            # 已翻到截止日期之前，可以停
            if str(rows[-1].get("startTime", "")) < cutoff:
                break
        print(f"共拉到 {len(out)} 条活动（服务端共 {total_pages} 页）")
        return out

    def get_download_url(self, ride_id: str) -> str:
        r = self.session.get(
            DOWNLOAD_URL.format(ride_id=ride_id), headers=self._auth_headers(), timeout=30
        )
        if r.status_code != 200:
            raise SyncError(f"取 FIT 地址失败 HTTP {r.status_code}")
        res = r.json()
        if res.get("code") != 0 or not res.get("data"):
            raise SyncError(f"取 FIT 地址失败: {res.get('message')}")
        d = res["data"]
        return d if isinstance(d, str) else (d.get("downloadUrl") or d.get("url") or d.get("fileUrl"))

    def download_fit(self, url: str) -> bytes:
        r = self.session.get(url, timeout=120)
        r.raise_for_status()
        if len(r.content) < 1000:
            raise SyncError(f"FIT 体积异常: {len(r.content)} 字节")
        return r.content

    # ------------------------------------------------------------ Intervals
    def upload(self, fit: bytes, ride_id: str, title: str) -> bool:
        if self.dry_run:
            print(f"[dry-run] 将上传 ride {ride_id} ({title}) {len(fit) / 1024:.0f} KB")
            return True
        url = INTERVALS_UPLOAD.format(athlete=self.intervals_id)
        params = {"external_id": f"igpsport_{ride_id}"}
        if title:
            params["name"] = title
        r = requests.post(
            url,
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"},
            auth=("API_KEY", self.intervals_key),
            params=params,
            files={"file": (f"igpsport_{ride_id}.fit", fit, "application/octet-stream")},
            timeout=120,
        )
        if r.status_code in (200, 201):
            body = {}
            try:
                body = r.json()
            except Exception:  # noqa: BLE001
                pass
            print(f"  上传成功 -> Intervals id={body.get('id', '?')}")
            return True
        if r.status_code == 429:
            print("  触发限流（429），5 秒后重试一次")
            time.sleep(5)
            r = requests.post(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"}, auth=("API_KEY", self.intervals_key), params=params, files={"file": (f"igpsport_{ride_id}.fit", fit, "application/octet-stream")}, timeout=120)
            if r.status_code in (200, 201):
                return True
        if r.status_code == 409:
            print("  已存在（409），跳过")
            return True
        if r.status_code == 401:
            print(f"  上传失败 HTTP 401（API Key 无效或 athlete id 不匹配）: {r.text[:200]}")
        else:
            print(f"  上传失败 HTTP {r.status_code}: {r.text[:300]}")
        return False

    # ------------------------------------------------------------ 主流程
    def sync(self) -> int:
        self.login()
        try:
            activities = self.fetch_activities()
        except SyncError as e:
            # preset token 过期时尝试回退账号密码登录
            if os.getenv("IGPSPORT_TOKEN", "").strip() and self.igp_user and self.igp_pass:
                print(f"[warn] token 失效（{e}），改用账号密码登录")
                os.environ.pop("IGPSPORT_TOKEN", None)
                self.login()
                activities = self.fetch_activities()
            else:
                raise

        # 只处理最近 SINCE_DAYS 天；按时间正序上传
        activities = [a for a in activities if str(a.get("startTime", "")) >= self._cutoff()]
        activities.sort(key=lambda a: str(a.get("startTime", "")))

        uploaded = skipped = failed = 0
        for act in activities:
            ride_id = str(act["rideId"])
            title = act.get("title") or "Ride"
            if ride_id in self.cache:
                skipped += 1
                continue
            if act.get("exerciseType") not in RIDE_TYPES:
                print(f"跳过非骑行活动 ride {ride_id}: exerciseType={act.get('exerciseType')} {title}")
                skipped += 1
                continue
            print(f"处理 ride {ride_id} | {act.get('startTime')} | {title}")
            try:
                url = self.get_download_url(ride_id)
                fit = self.download_fit(url)
                ok = self.upload(fit, ride_id, title)
                if ok:
                    uploaded += 1
                    self.cache.add(ride_id)
                    self._save_cache()
                else:
                    failed += 1
            except Exception as e:  # noqa: BLE001
                failed += 1
                print(f"  处理失败: {e}")

        print(f"\n完成：新上传 {uploaded} 条，已存在/跳过 {skipped} 条，失败 {failed} 条")
        return 0 if failed == 0 else 1

    def _cutoff(self) -> str:
        return (datetime.now() - timedelta(days=self.since_days)).strftime("%Y.%m.%d")


def main() -> int:
    try:
        return IGPToIntervalsSync().sync()
    except SyncError as e:
        print(f"[error] {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
