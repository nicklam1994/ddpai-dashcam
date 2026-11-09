"""高階相機物件：把 transport 的原始命令包成好用的方法。"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from . import discovery
from .models import CameraEvent, CameraFile, DeviceInfo, StorageInfo, human_size, parse_storage
from .parser import errcode, find_dict, find_list, maybe_json
from .transport import (
    PROBE_COMMANDS,
    STRATEGIES,
    Strategy,
    Transport,
    TransportError,
    strategy_from_id,
)

log = logging.getLogger(__name__)

ProgressFn = Callable[[int, Optional[int]], None]

CMD_FILES = {False: "APP_PlaybackListReq", True: "APP_PlaybackListReq_RearCam"}
CMD_EVENTS = {False: "APP_EventListReq", True: "APP_EventListReq_RearCam"}
CMD_STORAGE = ("API_GetStorageInfo", "API_GetCamWifiCapacity", "API_GetBaseInfo")
CMD_BASE_INFO = ("API_GetBaseInfo", "G_DEV_TYPE")

# 相機端「照片清單」候選命令。實測 Mini3 Pro 全部不支援（0x7700003C），
# 但其他世代/韌體可能有一支可用，所以保留探測。
PHOTO_LIST_CMDS = (
    "APP_PhotoListReq",
    "API_PhotoListReq",
    "API_GetPhotoList",
    "APP_AlbumListReq",
    "API_AlbumListReq",
    "APP_PicListReq",
    "API_PicListReq",
    "APP_PhotoEventListReq",
    "API_GetThumbList",
    "APP_ThumbListReq",
)

DEFAULT_PASSWORD = os.environ.get("DDPAI_PASSWORD", "")
CHUNK = 64 * 1024


class CameraError(RuntimeError):
    """相機層級的錯誤（可讀訊息，已含建議動作）。"""


class CameraUnreachable(CameraError):
    """連不上相機。"""


class Camera:
    """一台 DDPAI 行車紀錄器。"""

    def __init__(
        self,
        host: Optional[str] = None,
        password: str = "",
        timeout: float = 8.0,
        transport: Optional[Transport] = None,
        auto_discover: bool = True,
    ) -> None:
        self.timeout = timeout
        self.password = password or DEFAULT_PASSWORD
        self._size_scale: Optional[int] = None
        self._photo_cap: Optional[Dict[str, Any]] = None
        if transport is not None:
            self.transport = transport
        else:
            resolved = host or os.environ.get("DDPAI_HOST", "")
            if not resolved and auto_discover:
                resolved = discovery.discover(timeout=min(timeout, 3.0), password=self.password) or ""
            if not resolved:
                raise CameraUnreachable(
                    "找不到相機。請確認電腦已連上 DDPAI_XXXX 的 Wi-Fi，"
                    "或用 --host 193.168.0.1 指定 IP。"
                )
            self.transport = Transport(host=resolved, timeout=timeout, password=self.password)

    # ── 生命週期 ────────────────────────────────────────────────
    @property
    def host(self) -> str:
        return self.transport.host

    def close(self) -> None:
        self.transport.close()

    def __enter__(self) -> "Camera":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # ── 連線 ────────────────────────────────────────────────────
    def connect(self) -> Strategy:
        try:
            return self.transport.detect()
        except TransportError as exc:
            raise CameraUnreachable(str(exc)) from exc

    def is_connected(self) -> bool:
        return discovery.tcp_open(self.host, timeout=1.0)

    # ── 資訊 ────────────────────────────────────────────────────
    def raw(self, cmd: str, params: Optional[Dict[str, Any]] = None) -> Any:
        return self.transport.request(cmd, params)

    def info(self) -> DeviceInfo:
        last: Optional[Exception] = None
        for cmd in CMD_BASE_INFO:
            try:
                payload = self.transport.request(cmd)
            except TransportError as exc:
                last = exc
                continue
            data = find_dict(payload)
            if data:
                return DeviceInfo.from_raw(data)
        raise CameraError(f"讀不到設備資訊：{last}")

    def storage(self) -> Optional[StorageInfo]:
        """多來源找容量：不同韌體把容量放在不同 cmd / 不同鍵。"""
        for cmd in CMD_STORAGE:
            try:
                payload = self.transport.request(cmd)
            except TransportError:
                continue
            candidates = [payload, find_dict(payload)]
            inner = find_dict(payload)
            if isinstance(inner, dict):
                candidates.append(inner)
            for candidate in candidates:
                if isinstance(candidate, dict):
                    parsed = parse_storage(candidate, source=cmd)
                    if parsed:
                        return parsed
            # 有些韌體把容量塞在字串化的 data 裡
            data = payload.get("data") if isinstance(payload, dict) else None
            decoded = maybe_json(data)
            if isinstance(decoded, dict):
                parsed = parse_storage(decoded, source=cmd)
                if parsed:
                    return parsed
        return None

    # ── 檔案清單 ────────────────────────────────────────────────
    def _size_multiplier(self, sample: Optional[CameraFile]) -> int:
        """判斷清單裡的 `size` 是 bytes 還是 KB。

        實測 Mini3 Pro 回 `size: 143360`，而檔案實際是 146,800,640 bytes
        —— 也就是 KB。做法是拿一個檔案的 Range 總長度去比對，比值接近
        1024 就是 KB。判斷一次後快取在實例上。
        """
        if self._size_scale is not None:
            return self._size_scale
        self._size_scale = 1
        if sample is None or not sample.size:
            return 1
        real = self.transport.remote_size(sample.name)
        if not real:
            return 1
        ratio = real / sample.size
        if 900 <= ratio <= 1100:
            self._size_scale = 1024
        elif ratio >= 0.9:
            self._size_scale = 1
        log.debug("size 單位判定：乘以 %d（清單 %s vs 實際 %s）", self._size_scale, sample.size, real)
        return self._size_scale

    def files(self, rear: bool = False) -> List[CameraFile]:
        payload = self.transport.request(CMD_FILES[bool(rear)])
        rows = find_list(payload, keys=("file", "files", "list", "data", "items"))
        camera = "rear" if rear else "front"
        files = [CameraFile.from_raw(row, camera=camera) for row in rows]
        files = [f for f in files if f.name]
        if files:
            scale = self._size_multiplier(files[0])
            if scale != 1:
                files = [f.rescaled(scale) for f in files]
        return files

    def events(self, rear: bool = False) -> List[CameraFile]:
        payload = self.transport.request(CMD_EVENTS[bool(rear)])
        rows = find_list(payload, keys=("event", "events", "file", "list", "data"))
        camera = "rear" if rear else "front"
        events = [
            CameraFile.from_raw(row, kind="event", camera=camera)
            for row in rows
        ]
        return [e for e in events if e.name]

    def parking_events(self) -> List[CameraFile]:
        payload = self.transport.request("APP_ParkingEventListReq")
        rows = find_list(payload, keys=("event", "events", "file", "list", "data"))
        return [CameraFile.from_raw(row, kind="parking") for row in rows if row]

    # ── 相機端相簿 ──────────────────────────────────────────────
    def photo_support(self) -> Dict[str, Any]:
        """探測這台韌體有沒有「相機內建照片」。

        實測 Mini3 Pro v7.1.0.48：24 支照片清單 cmd 全部回
        `0x7700003C`（不支援），播放清單 166 個檔案全是 .mp4，
        SD 卡上確實沒有相片。DDPAI App 的「抓拍」是從即時影像取 frame
        存到手機，不寫 SD 卡 —— 所以本專案的拍照也存到電腦相冊。
        """
        if self._photo_cap is not None:
            return self._photo_cap

        for cmd in PHOTO_LIST_CMDS:
            try:
                payload = self.transport.request(cmd, timeout=min(self.timeout, 5.0))
            except TransportError:
                continue
            code = errcode(payload)
            if code not in (0, None):
                continue
            items = [
                CameraFile.from_raw(row, kind="photo")
                for row in find_list(payload)
            ]
            items = [item for item in items if item.name]
            self._photo_cap = {
                "supported": True,
                "cmd": cmd,
                "items": items,
                "reason": "",
            }
            return self._photo_cap

        self._photo_cap = {
            "supported": False,
            "cmd": None,
            "items": [],
            "reason": "此韌體沒有照片清單 API（回 0x7700003C 不支援），"
                      "SD 卡上只有錄影檔；抓拍由即時影像擷取，存在電腦端相冊",
        }
        return self._photo_cap

    def camera_album(self, limit: int = 0) -> Dict[str, Any]:
        """相機端可看的媒體：照片、事件、錄影。

        照片部分：若韌體有照片清單 API 就用它；否則退回「事件縮圖」
        （EventListReq 的 imgname，可在根目錄直接下載 —— 這是本機韌體
        唯一能列舉的圖片來源）。抓拍照片只能靠 `capture()` 產生當下取得，
        因為韌體沒有提供「列出所有抓拍」的 API。
        """
        support = self.photo_support()
        if support["supported"]:
            photos = support["items"]
            photo_source = "api"
        else:
            photos = self.event_photos()
            photo_source = "event-thumbs"

        events = self.events()
        videos = self.files()

        def trim(items: List[CameraFile]) -> List[CameraFile]:
            return items[:limit] if limit else items

        return {
            "photos": {
                "supported": bool(photos),
                "source": photo_source,
                "reason": "" if photos else support["reason"],
                "capture_supported": True,
                "count": len(photos),
                "items": [item.to_dict() for item in trim(photos)],
            },
            "events": {
                "count": len(events),
                "items": [item.to_dict() for item in trim(events)],
            },
            "videos": {
                "count": len(videos),
                "items": [item.to_dict() for item in trim(videos)],
            },
        }

    # ── 抓拍（需要登入）──────────────────────────────────────────
    def login(self, user: str = "admin", password: str = "admin") -> bool:
        return self.transport.login(user=user, password=password)

    def mailbox(self, clear: bool = False) -> List[Dict[str, Any]]:
        """讀 mailbox 訊息。相機用這個通知「有新檔案／刪了哪個檔案」。

        實測（Mini3 Pro v7.1.0.48）抓拍後會出現：

            {"msgid":"MSG_EventOccured",
             "data":"{\\"imgname\\":\\"G_20261101131646_050_0000_X.jpg\\",\\"size\\":\\"3072\\"}"}
            {"msgid":"MSG_DeleteEvent","data":"{\\"file\\":[\\"G_20261031035114_009_0015_L.jpg\\"]}"}
        """
        payload = self.transport.request("API_GetMailboxData")
        from .parser import maybe_json

        body = payload.get("data") if isinstance(payload, dict) else payload
        body = maybe_json(body)
        messages = find_list(body, keys=("msg", "message", "messages", "data"))
        parsed = []
        for item in messages:
            entry = dict(item)
            entry["data"] = maybe_json(entry.get("data"))
            parsed.append(entry)
        return parsed

    def capture(self, timeout: float = 12.0) -> Optional[CameraFile]:
        """叫相機自己抓拍一張（存在相機 SD 卡上，不是從串流截圖）。

        流程：登入 → API_CameraCapture → 從 mailbox 取新檔名。
        照片以 `G_<YYYYMMDDHHMMSS>_<序號>_<時長>_X.jpg` 掛在相機根目錄，
        可透過 `photo_url()` 直接下載。

        回傳 CameraFile，失敗回 None（例如未登入、相機不支援）。
        """
        if not self.transport.logged_in:
            self.login()

        before = {item.get("name") for item in self.mailbox()}
        try:
            self.transport.request("API_CameraCapture", timeout=timeout)
        except TransportError as exc:
            log.debug("抓拍失敗：%s", exc)
            return None

        # 相機非同步寫檔，mailbox 可能要幾百毫秒才出現
        for _ in range(6):
            for message in self.mailbox():
                if message.get("msgid") != "MSG_EventOccured":
                    continue
                data = message.get("data") or {}
                name = str(data.get("imgname") or "").strip()
                if name.lower().endswith((".jpg", ".jpeg")):
                    return CameraFile.from_raw(
                        {"name": name, "size": data.get("size")}, kind="photo"
                    )
            time.sleep(0.4)
        return None

    def photo_url(self, name: str) -> str:
        """照片／事件縮圖都是根目錄下的檔名，例如 G_....jpg / N_....jpg。"""
        return f"{self.transport.base_url}/{name.lstrip('/')}"

    def download_photo(self, name: str, dest_dir: str | Path = "photos",
                       progress: Optional[ProgressFn] = None) -> Path:
        dest = Path(dest_dir).expanduser()
        dest.mkdir(parents=True, exist_ok=True)
        target = dest / os.path.basename(name)

        resp = self.transport.session.get(
            self.photo_url(name), headers=self.transport.headers(), stream=True,
            timeout=self.transport.timeout,
        )
        try:
            if resp.status_code != 200:
                raise CameraError(f"{name} 下載失敗：HTTP {resp.status_code}")
            total = int(resp.headers.get("Content-Length") or 0) or None
            done = 0
            with target.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=CHUNK):
                    if not chunk:
                        continue
                    fh.write(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done, total)
        finally:
            resp.close()
        return target

    def event_photos(self) -> List[CameraFile]:
        """事件縮圖（EventListReq 的 imgname），可在根目錄直接下載。"""
        payload = self.transport.request(CMD_EVENTS[False])
        rows = find_list(payload, keys=("event", "events", "file", "list", "data"))
        photos: List[CameraFile] = []
        for row in rows:
            img = row.get("imgname") or row.get("img")
            if isinstance(img, str) and img.lower().endswith((".jpg", ".jpeg")):
                item = CameraFile.from_raw(row, kind="photo")
                item.name = img
                # 事件列的 size 是「配對影片」的大小（10 MB），不是這張縮圖的。
                # 寧可顯示「—」也不要報錯數字。
                item.size = None
                photos.append(item)
        return photos

    # ── 刪除 / 鎖檔（需要登入）──────────────────────────────────
    def delete_files(self, names: List[str]) -> Dict[str, Any]:
        """刪除相機上的檔案（影片或照片）。

        APK 的 payload 是 `{"file": [name, ...]}`，POST JSON body。
        """
        if not names:
            raise CameraError("沒有指定要刪除的檔案")
        if not self.transport.logged_in:
            self.login()
        payload = {"file": [str(n).lstrip("/") for n in names]}
        self.transport.post_json("APP_DeleteEvent", payload)
        return {"deleted": payload["file"], "count": len(payload["file"])}

    def lock_file(self, name: str, locked: bool = True) -> Dict[str, Any]:
        """鎖定／解鎖影片，鎖住的片段不會被循環錄影覆蓋。

        APK 的 payload：`{"switch": "lock"|"unlock", "filename": <name>}`。
        對的士司機最實用的功能 —— 事故片段先鎖住再下載。
        """
        if not self.transport.logged_in:
            self.login()
        payload = {"switch": "lock" if locked else "unlock",
                   "filename": str(name).lstrip("/")}
        self.transport.post_json("API_SetLockFile", payload)
        return {"filename": payload["filename"], "locked": locked}

    def locked_files(self) -> List[CameraFile]:
        try:
            payload = self.transport.request("APP_LockedListReq")
        except TransportError:
            return []
        rows = find_list(payload, keys=("file", "files", "list", "data"))
        return [f for f in (CameraFile.from_raw(r) for r in rows) if f.name]

    # ── 下載 ────────────────────────────────────────────────────
    def download(
        self,
        name: str,
        dest_dir: str | Path = "downloads",
        overwrite: bool = False,
        progress: Optional[ProgressFn] = None,
        retries: int = 1,
    ) -> Path:
        """下載單一檔案，支援「已存在且大小相同就跳過」。"""
        name = name.strip()
        if not name:
            raise CameraError("檔名為空")

        dest = Path(dest_dir).expanduser()
        dest.mkdir(parents=True, exist_ok=True)
        local = dest / os.path.basename(name.lstrip("/"))

        remote_size = self.transport.head(name)
        if local.exists() and not overwrite and remote_size is not None:
            if local.stat().st_size == remote_size:
                if progress:
                    progress(remote_size, remote_size)
                log.debug("跳過（已下載）：%s", local.name)
                return local

        attempt = 0
        while True:
            attempt += 1
            try:
                self._stream_to_file(name, local, progress)
                return local
            except CameraError:
                if attempt > retries:
                    raise
                log.debug("下載失敗，重試 %d/%d：%s", attempt, retries, name)
                time.sleep(0.5)

    def _stream_to_file(self, name: str, local: Path, progress: Optional[ProgressFn]) -> None:
        try:
            resp = self.transport.open_stream(name)
        except Exception as exc:  # noqa: BLE001 - 網路層各種例外
            raise CameraError(f"連線失敗：{exc}") from exc

        if resp.status_code not in (200, 206):
            resp.close()
            raise CameraError(f"{name} 下載失敗：HTTP {resp.status_code}")

        total: Optional[int] = None
        if resp.headers.get("Content-Length"):
            try:
                total = int(resp.headers["Content-Length"])
            except ValueError:
                total = None

        downloaded = 0
        tmp = local.with_suffix(local.suffix + ".part")
        try:
            with tmp.open("wb") as handle:
                for chunk in resp.iter_content(chunk_size=CHUNK):
                    if not chunk:
                        continue
                    handle.write(chunk)
                    downloaded += len(chunk)
                    if progress:
                        progress(downloaded, total)
            tmp.replace(local)
        finally:
            resp.close()
        log.debug("完成 %s（%s）", local.name, human_size(downloaded))

    def download_many(
        self,
        files: Iterable[CameraFile | str],
        dest_dir: str | Path = "downloads",
        progress: Optional[ProgressFn] = None,
        super_download: bool = True,
    ) -> Dict[str, str]:
        """批次下載。預設會先開 super download（官方 App 也是這樣做）。"""
        names = [f.name if isinstance(f, CameraFile) else str(f) for f in files]
        results: Dict[str, str] = {}
        if super_download:
            self.set_super_download(True)
        try:
            for name in names:
                try:
                    path = self.download(name, dest_dir, progress=progress)
                    results[name] = str(path)
                except CameraError as exc:
                    results[name] = f"ERROR: {exc}"
        finally:
            if super_download:
                self.set_super_download(False)
        return results

    def download_latest(self, count: int = 1, **kwargs) -> Dict[str, str]:
        files = sorted(self.files(), key=lambda f: f.start.timestamp() if f.start else 0, reverse=True)
        return self.download_many(files[:count], **kwargs)

    def set_super_download(self, enabled: bool) -> bool:
        for cmd in ("API_SuperDownload", "APP_SuperDownload"):
            try:
                payload = self.transport.request(cmd, {"switch": "on" if enabled else "off"})
            except TransportError:
                continue
            code = errcode(payload)
            return code in (None, 0)
        return False

    # ── 其他 ────────────────────────────────────────────────────
    def snapshot(self, dest: Optional[str | Path] = None) -> Optional[Path]:
        """抓一張即時照片。

        優先走 RTSP + ffmpeg（實測 Mini3 Pro 有效、解析度 1280×720）；
        沒有 ffmpeg 時才退回 `API_CameraCapture`（多數韌體沒這支）。
        """
        from . import live

        target = Path(dest or f"snapshot_{time.strftime('%Y%m%d_%H%M%S')}.jpg")
        if live.available():
            frame = live.grab_frame(self.rtsp_url())
            target.write_bytes(frame)
            return target

        payload = self.transport.request("API_CameraCapture")
        data = find_dict(payload)
        remote = None
        for key in ("path", "file", "name", "imgname"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                remote = value.strip()
                break
        if not remote:
            return None
        resp = self.transport.open_stream(remote)
        try:
            if resp.status_code != 200:
                return None
            target.write_bytes(resp.content)
        finally:
            resp.close()
        return target

    def rtsp_url(self, rear: bool = False) -> str:
        host = self.host.replace("http://", "").replace("https://", "").split("/")[0]
        if ":" in host:  # 去掉自訂埠，RTSP 固定 554
            host = host.split(":")[0]
        return f"rtsp://{host}:554/liveRTSP/{'av5' if rear else 'av4'}"

    def reboot(self) -> bool:
        try:
            self.transport.request("API_Reboot")
        except TransportError:
            return False
        return True

    # ── 診斷 ────────────────────────────────────────────────────
    def doctor(self, full_matrix: bool = False) -> Dict[str, Any]:
        """回傳診斷報告：連線、命中策略、各 cmd 可用性、原始回應樣本。"""
        report: Dict[str, Any] = {
            "host": self.host,
            "tcp": self.is_connected(),
            "strategy": None,
            "session": bool(self.transport.session_token),
            "commands": {},
            "notes": [],
        }
        try:
            self.connect()
        except CameraUnreachable as exc:
            report["error"] = str(exc)
            report["notes"].append("連不上：先確認 Wi-Fi 已連上 DDPAI_XXXX，並可 ping 到相機 IP。")
            return report

        report["strategy"] = self.transport.strategy.id if self.transport.strategy else None
        report["session"] = bool(self.transport.session_token)

        for cmd in PROBE_COMMANDS + ("API_GetStorageInfo", "API_GetMailboxData"):
            try:
                payload = self.transport.request(cmd, timeout=min(self.timeout, 4.0))
                rows = find_list(payload)
                report["commands"][cmd] = {
                    "ok": True,
                    "errcode": errcode(payload),
                    "rows": len(rows),
                    "keys": sorted(payload.keys())[:12] if isinstance(payload, dict) else type(payload).__name__,
                }
            except (TransportError, CameraError) as exc:
                report["commands"][cmd] = {"ok": False, "error": str(exc)[:160]}

        if full_matrix:
            report["matrix"] = self.transport.probe_matrix()

        if report["strategy"] in ("vcam-get-doilel", "cgi-get-doilel"):
            report["notes"].append("此韌體需要 `doi-lel: 1` header（與 visiondash 一致）。")
        if not report["session"]:
            report["notes"].append("未取得 session token；多數唯讀操作仍可用，必要時設 DDPAI_PASSWORD。")
        return report
