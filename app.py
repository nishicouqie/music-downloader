#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
app.py —— 音乐下载器 桌面版

两种运行方式：
  python app.py            弹出原生窗口（pywebview + WebView2）
  python app.py --serve    起本地网页服务，用浏览器打开（开发/备用）

界面代码在 ui/ 目录，业务逻辑全在 mcore.py。
"""

import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mcore as M
from mcore import Config, Job, MusicError

APP_DIR = Path(__file__).resolve().parent
VERSION = "2.9"


def _res_dir():
    """界面资源目录：打包后从 PyInstaller 解包目录取"""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent


UI_DIR = _res_dir() / "ui"

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                      # noqa: BLE001
    pass


# ============================================================ 事件总线

class Bus:
    def __init__(self):
        self.mode = "webview"
        self.window = None
        self.subs = []
        self.lock = threading.Lock()

    def subscribe(self):
        q = queue.Queue()
        with self.lock:
            self.subs.append(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            if q in self.subs:
                self.subs.remove(q)

    def show_window(self):
        """把被隐藏的窗口显示出来（静默启动后，用户双击 exe 就能唤回）"""
        w = self.window
        if w is None:
            return False
        try:
            w.show()
            try:
                w.on_top = True
                w.on_top = False
            except Exception:                       # noqa: BLE001
                pass
            return True
        except Exception:                           # noqa: BLE001
            return False

    def push(self, evt):
        """多条并发线会同时往界面推事件，evaluate_js 不是线程安全的，
        所以这里整体串行化。"""
        if self.mode == "webview" and self.window is not None:
            try:
                payload = json.dumps(evt, ensure_ascii=False)
                with self.lock:
                    self.window.evaluate_js(
                        f"window.__push && window.__push({payload})")
                return
            except Exception:                          # noqa: BLE001
                pass
        with self.lock:
            subs = list(self.subs)
        for q in subs:
            try:
                q.put_nowait(evt)
            except Exception:                          # noqa: BLE001
                pass


BUS = Bus()


# ============================================================ API

class Api:
    def __init__(self):
        self.cfg = Config()
        self.jobs = {}
        self.lock = threading.Lock()

    # ---------- 基础 ----------
    def hello(self):
        return {"ok": True, "version": VERSION,
                "outputDir": self.cfg.data.get("outputDir"),
                "hasCookie": bool(self.cfg.active_cookie()),
                "cookieCount": len([c for c in self.cfg.cookie_list()
                                    if c.get("enabled") and c.get("value")])}

    def get_settings(self):
        d = dict(self.cfg.data)
        # 出于安全，cookie 值只回传掩码，前端编辑时再单独取
        d["cookies"] = [{"id": c["id"], "name": c.get("name", ""),
                         "enabled": c.get("enabled", True),
                         "note": c.get("note", ""),
                         "masked": self._mask(c.get("value", "")),
                         "hasValue": bool(c.get("value"))}
                        for c in self.cfg.cookie_list()]
        return d

    @staticmethod
    def _mask(v):
        v = (v or "")
        if len(v) <= 12:
            return "•" * len(v)
        return v[:6] + "•" * 12 + v[-4:]

    def save_settings(self, patch):
        try:
            for k in ("outputDir", "format", "coverMax", "coverSource",
                      "sourceOrder", "writeLrc", "embedLyrics", "embedCover",
                      "activeCookieId"):
                if k in patch:
                    self.cfg.data[k] = patch[k]
            self.cfg.save()
            return {"ok": True}
        except Exception as e:                         # noqa: BLE001
            return {"ok": False, "error": {"message": str(e)}}

    # ---------- cookie ----------
    def add_cookie(self, name, value, note=""):
        try:
            value = (value or "").strip()
            if not value:
                return {"ok": False, "error": {
                    "message": "Cookie 内容不能为空",
                    "hint": "粘贴 MUSIC_U 的值，或完整 cookie 串"}}
            cid = self.cfg.add_cookie(name, value, note)
            return {"ok": True, "id": cid}
        except Exception as e:                         # noqa: BLE001
            return {"ok": False, "error": {"message": f"保存失败：{e}"}}

    def update_cookie(self, cid, patch):
        try:
            if patch.get("value"):
                patch["value"] = patch["value"].strip()
            self.cfg.update_cookie(cid, **{k: v for k, v in patch.items()
                                           if k in ("name", "value", "enabled",
                                                    "note")})
            return {"ok": True}
        except Exception as e:                         # noqa: BLE001
            return {"ok": False, "error": {"message": str(e)}}

    def remove_cookie(self, cid):
        self.cfg.remove_cookie(cid)
        return {"ok": True}

    def set_active_cookie(self, cid):
        self.cfg.data["activeCookieId"] = cid
        self.cfg.save()
        return {"ok": True}

    def get_cookie_value(self, cid):
        for c in self.cfg.cookie_list():
            if c["id"] == cid:
                return {"ok": True, "value": c.get("value", "")}
        return {"ok": False, "error": {"message": "找不到这个账号"}}

    def test_cookie(self, value=None, cid=None):
        """测试 cookie：查账号 + 真实探针取无损直链"""
        try:
            if value is None and cid:
                for c in self.cfg.cookie_list():
                    if c["id"] == cid:
                        value = c.get("value", "")
                        break
            if not value:
                return {"ok": False, "error": {
                    "message": "没有可测试的 Cookie",
                    "hint": "先填写 MUSIC_U 的值"}}
            r = M.probe_cookie(value)
            return {"ok": True, "result": r}
        except Exception as e:                         # noqa: BLE001
            return {"ok": False, "error": {
                "message": f"测试失败：{e}", "hint": "检查网络后重试"}}

    # ---------- 搜索 ----------
    def search(self, query):
        try:
            query = (query or "").strip()
            if not query:
                return {"ok": False, "error": {"message": "请输入歌名或粘贴链接"}}

            # 直接给链接或纯数字 ID
            m = __import__("re").search(r"[?&#/]id=(\d+)", query)
            if not m:
                m = __import__("re").match(r"^\s*(\d{4,})\s*$", query)
            if m:
                sid = m.group(1)
                try:
                    d = M.song_detail(sid)
                    return {"ok": True, "results": [{
                        "id": d["id"], "title": d["title"],
                        "artist": d["artist"], "album": d["album"],
                        "cover": d["cover"], "duration": d["duration"],
                        "vip": d.get("fee") in (1, 4), "_score": 1.0,
                        "direct": True}]}
                except MusicError as e:
                    return {"ok": False, "error": e.to_dict()}

            rows = M.search_songs(query, limit=20)
            if not rows:
                return {"ok": False, "error": {
                    "message": f"没搜到「{query}」",
                    "hint": "试试只输入歌名；日文歌可以用中文译名或罗马音，"
                            "也可以直接粘贴网易云歌曲链接"}}
            best = M.pick_best(rows, query)
            for i, r in enumerate(rows):
                r["_best"] = (r is best)
            return {"ok": True, "results": rows}
        except MusicError as e:
            return {"ok": False, "error": e.to_dict()}
        except Exception as e:                         # noqa: BLE001
            return {"ok": False, "error": {
                "message": f"搜索出错：{type(e).__name__}: {e}",
                "hint": "稍后重试", "detail": traceback.format_exc()[-600:]}}

    # ---------- 下载 ----------
    def start_download(self, song, from_bridge=False):
        try:
            song = dict(song or {})
            if not song.get("id"):
                return {"ok": False, "error": {"message": "这条结果缺少歌曲 ID"}}
            jid = f"j{int(time.time()*1000)}"
            job = Job(jid, song, self.cfg, BUS.push)
            with self.lock:
                self.jobs[jid] = job
            # 浏览器扩展发起时，先让界面知道有这么个任务，否则界面会把
            # 后续所有进度事件当成「不认识的 jobId」直接丢掉。
            if from_bridge:
                try:
                    BUS.push({"type": "job-new", "jobId": jid,
                              "song": {"id": song.get("id"),
                                       "title": song.get("title") or "",
                                       "artist": song.get("artist") or ""}})
                except Exception:                      # noqa: BLE001
                    pass
            threading.Thread(target=job.run, daemon=True).start()
            return {"ok": True, "jobId": jid}
        except Exception as e:                         # noqa: BLE001
            return {"ok": False, "error": {"message": f"启动失败：{e}"}}

    def job_snapshot(self, job_id=None, song_id=None):
        """给浏览器扩展查进度。job_id 优先，否则按歌曲 ID 找最近一个。"""
        with self.lock:
            if job_id:
                job = self.jobs.get(job_id)
            elif song_id:
                job = None
                for j in self.jobs.values():
                    if str(j.song.get("id")) == str(song_id):
                        job = j                       # 取最后一个（最近的）
            else:
                job = None
        return job.snapshot() if job else None

    def jobs_snapshot(self, limit=20):
        with self.lock:
            items = list(self.jobs.values())[-limit:]
        return [j.snapshot() for j in items]

    def probe_file(self, path):
        try:
            info = M.probe_audio(path)
            if not info:
                return {"ok": False, "error": {"message": "文件不存在或已被移动"}}
            info.update(M.audio_stream_info(path))
            return {"ok": True, "info": info}
        except Exception as e:                         # noqa: BLE001
            return {"ok": False, "error": {"message": str(e)}}

    # ---------- 系统 ----------
    def open_folder(self, path):
        try:
            p = Path(path)
            if p.is_file():
                subprocess.Popen(["explorer", "/select,", str(p)])
            elif p.is_dir():
                os.startfile(str(p))                   # noqa: S606
            else:
                return {"ok": False, "error": {"message": "路径不存在"}}
            return {"ok": True}
        except Exception as e:                         # noqa: BLE001
            return {"ok": False, "error": {"message": str(e)}}

    def pick_folder(self, current=""):
        try:
            import webview
            r = webview.windows[0].create_file_dialog(
                webview.FOLDER_DIALOG, directory=current or "")
            if r:
                return {"ok": True, "path": r[0] if isinstance(r, (list, tuple)) else r}
            return {"ok": False, "cancelled": True}
        except Exception as e:                         # noqa: BLE001
            return {"ok": False, "error": {"message": f"无法打开文件夹选择器：{e}"}}


API = Api()


# ============================================================ 网页模式服务

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path: Path):
        if not path.exists() or not path.is_file():
            self.send_error(404)
            return
        ctype = {".html": "text/html; charset=utf-8",
                 ".css": "text/css; charset=utf-8",
                 ".js": "application/javascript; charset=utf-8",
                 ".svg": "image/svg+xml", ".png": "image/png",
                 ".ico": "image/x-icon"}.get(path.suffix.lower(),
                                             "application/octet-stream")
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _html_with_marker(self, path: Path):
        """网页模式：注入环境标记，前端据此区分「浏览器 + 本地服务」和
        「pywebview 原生窗口」（两者都是 http 协议，无法用 protocol 区分）"""
        html = path.read_text(encoding="utf-8")
        html = html.replace(
            "</head>", "<script>window.__MODE_SERVE__=1;</script></head>", 1)
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/api/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = BUS.subscribe()
            try:
                while True:
                    try:
                        evt = q.get(timeout=15)
                        data = json.dumps(evt, ensure_ascii=False)
                        self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
            except Exception:                          # noqa: BLE001
                pass
            finally:
                BUS.unsubscribe(q)
            return
        if u.path in ("/", "/index.html"):
            return self._html_with_marker(UI_DIR / "index.html")
        rel = u.path.lstrip("/")
        target = (UI_DIR / rel).resolve()
        if not str(target).startswith(str(UI_DIR.resolve())):
            self.send_error(403)
            return
        self._file(target)

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if not u.path.startswith("/api/"):
            self.send_error(404)
            return
        name = u.path[5:]
        fn = getattr(API, name, None)
        if not callable(fn) or name.startswith("_"):
            return self._json({"ok": False,
                               "error": {"message": f"未知接口 {name}"}}, 404)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            args = json.loads(self.rfile.read(n) or b"[]") if n else []
            if not isinstance(args, list):
                args = [args]
            self._json(fn(*args))
        except Exception as e:                         # noqa: BLE001
            self._json({"ok": False, "error": {
                "message": f"{type(e).__name__}: {e}",
                "detail": traceback.format_exc()[-600:]}}, 500)


# ============================================================ 浏览器扩展联动
# 浏览器扩展点「完整下载」时，会 POST 一个歌曲 ID 到本机这个接口，
# 这里把它变成一次普通的下载任务（无损 + 标签 + 封面 + 歌词）。
# 只监听 127.0.0.1，不接受局域网访问。

BRIDGE_PORT = 8765


class BridgeHandler(BaseHTTPRequestHandler):
    """给浏览器扩展用的极简接口：GET /ping、POST /download"""

    api = None
    server_version = "MusicDL-Bridge/1.0"
    sys_version = ""

    def log_message(self, fmt, *args):              # noqa: A003
        return                                      # 静音，别污染控制台

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")

    def _json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:                           # noqa: BLE001
            pass

    def do_OPTIONS(self):                           # noqa: N802
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):                               # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/ping":
            self._json(200, {"ok": True, "app": "music-downloader",
                             "version": VERSION, "port": BRIDGE_PORT})
            return
        if path == "/job":
            jid = (qs.get("id") or [""])[0]
            sid = (qs.get("sid") or [""])[0]
            snap = self.api.job_snapshot(job_id=jid or None,
                                         song_id=sid or None)
            if snap is None:
                self._json(404, {"ok": False, "error": "没有找到这个任务"})
            else:
                self._json(200, {"ok": True, "job": snap})
            return
        if path == "/jobs":
            self._json(200, {"ok": True, "jobs": self.api.jobs_snapshot()})
            return
        if path == "/config":
            cfg = self.api.cfg.data
            self._json(200, {"ok": True, "config": {
                "outputDir": cfg.get("outputDir") or "",
                "format": cfg.get("format") or "both",
                "writeLrc": bool(cfg.get("writeLrc", True)),
                "browserBridge": bool(cfg.get("browserBridge", True)),
            }})
            return
        self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):                              # noqa: N802
        path = self.path.split("?")[0]

        if path == "/show":
            ok = BUS.show_window()
            self._json(200 if ok else 503, {"ok": ok})
            return

        if path == "/config":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(min(n, 65536)) if n > 0 else b"{}"
                data = json.loads(raw.decode("utf-8") or "{}")
            except Exception as e:                  # noqa: BLE001
                self._json(400, {"ok": False, "error": f"请求体不是合法 JSON：{e}"})
                return
            od = str(data.get("outputDir") or "").strip()
            if od:
                try:
                    Path(od).mkdir(parents=True, exist_ok=True)
                except Exception as e:              # noqa: BLE001
                    self._json(400, {"ok": False,
                                     "error": f"这个目录建不出来：{e}"})
                    return
                self.api.cfg.data["outputDir"] = od
                self.api.cfg.save()
                self._json(200, {"ok": True, "config": {
                    "outputDir": od}})
            else:
                self._json(400, {"ok": False, "error": "outputDir 不能为空"})
            return

        if path == "/open-folder":
            try:
                od = self.api.cfg.data.get("outputDir") or ""
                if od and Path(od).is_dir():
                    os.startfile(od)                # noqa: S606
                    self._json(200, {"ok": True})
                else:
                    self._json(400, {"ok": False, "error": "目录不存在"})
            except Exception as e:                  # noqa: BLE001
                self._json(500, {"ok": False, "error": str(e)})
            return

        if path != "/download":
            self._json(404, {"ok": False, "error": "not found"})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(min(n, 65536)) if n > 0 else b"{}"
            data = json.loads(raw.decode("utf-8") or "{}")
        except Exception as e:                      # noqa: BLE001
            self._json(400, {"ok": False, "error": f"请求体不是合法 JSON：{e}"})
            return

        sid = str(data.get("id") or "").strip()
        if not sid.isdigit():
            self._json(400, {"ok": False, "error": "缺少合法的歌曲 id"})
            return

        try:
            r = self.api.start_download({
                "id": sid,
                "title": data.get("title") or "",
                "artist": data.get("artist") or "",
            }, from_bridge=True)
        except Exception as e:                      # noqa: BLE001
            self._json(500, {"ok": False, "error": f"启动失败：{e}"})
            return
        self._json(200 if r.get("ok") else 400, r)


class BridgeServer(ThreadingHTTPServer):
    """Windows 上 SO_REUSEADDR 允许两个进程绑同一端口，连接会被老进程抢走，
    表现得像「接口时好时坏」。关掉它，让重复绑定直接失败并报清楚。"""
    allow_reuse_address = False
    daemon_threads = True


def start_bridge(api):
    """后台线程开接口。失败只在控制台提示，绝不影响主程序。"""
    try:
        enabled = bool(api.cfg.data.get("browserBridge", True))
    except Exception:                               # noqa: BLE001
        enabled = True
    if not enabled:
        print("[bridge] 设置里已关闭浏览器联动")
        return None
    try:
        BridgeHandler.api = api
        srv = BridgeServer(("127.0.0.1", BRIDGE_PORT), BridgeHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print(f"[bridge] 浏览器联动已就绪：http://127.0.0.1:{BRIDGE_PORT}")
        return srv
    except OSError as e:                            # 端口被占（可能开了两个实例）
        print(f"[bridge] 端口 {BRIDGE_PORT} 用不了，浏览器联动不可用：{e}")
        return None
    except Exception as e:                          # noqa: BLE001
        print(f"[bridge] 启动失败：{e}")
        return None


# ---------------------------------------------------------------- musicdl:// 协议

PROTOCOL_KEY = r"Software\Classes\musicdl"


def register_protocol():
    """把 musicdl:// 注册到当前用户，不需要管理员权限。
    扩展点「完整下载」时就能把本程序拉起来。"""
    if sys.platform != "win32":
        return False
    try:
        import winreg
        if getattr(sys, "frozen", False):
            cmd = f'"{sys.executable}" "%1"'
        else:
            cmd = f'"{sys.executable}" "{Path(__file__).resolve()}" "%1"'
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, PROTOCOL_KEY) as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ,
                              "URL:音乐下载器 协议")
            winreg.SetValueEx(k, "URL Protocol", 0, winreg.REG_SZ, "")
        with winreg.CreateKey(
                winreg.HKEY_CURRENT_USER, PROTOCOL_KEY + r"\shell\open\command") as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, cmd)
        return True
    except Exception as e:                          # noqa: BLE001
        print(f"[protocol] 注册 musicdl:// 失败：{e}")
        return False


def parse_musicdl_url(argv):
    """解析 musicdl:// 的动作，返回 dict 或 None。

      musicdl://download?id=xxx&silent=1&dir=...   下载一首歌
      musicdl://show                               把窗口调出来
      musicdl://openfolder?path=...                只打开一个文件夹就退出
    """
    for a in argv:
        a = str(a or "").strip().strip('"').strip("'")
        if not a or not a.lower().startswith("musicdl:"):
            continue
        try:
            q = urllib.parse.urlparse(a)
            params = urllib.parse.parse_qs(q.query or "")
            action = (q.netloc or q.path or "").strip("/").lower()

            if action == "openfolder":
                return {"action": "openfolder",
                        "path": (params.get("path") or [""])[0].strip()}

            if action == "show":
                return {"action": "show"}

            sid = (params.get("id") or [""])[0].strip()
            if sid.isdigit():
                silent = (params.get("silent") or ["0"])[0] not in (
                    "0", "", "false", "False")
                return {"action": "download", "song_id": sid,
                        "silent": silent,
                        "out_dir": (params.get("dir") or [""])[0].strip()}
        except Exception:                           # noqa: BLE001
            pass
    return None


def apply_output_dir(path_str):
    """扩展通过协议把目录带过来了：套用它，建不出来就忽略。"""
    if not path_str:
        return
    try:
        p = Path(path_str)
        p.mkdir(parents=True, exist_ok=True)
        API.cfg.data["outputDir"] = str(p)
        API.cfg.save()
        print(f"[protocol] 输出目录已设为 {p}", flush=True)
    except Exception as e:                          # noqa: BLE001
        print(f"[protocol] 目录用不了，保持原设置：{e}", flush=True)


def ask_existing_show():
    """已经有一个实例在跑时，让它把窗口显示出来。"""
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{BRIDGE_PORT}/show",
                                     method="POST")
        with urllib.request.urlopen(req, timeout=3) as r:
            return r.status == 200
    except Exception:                               # noqa: BLE001
        return False


def run_serve(port, open_browser=True):
    BUS.mode = "server"
    start_bridge(API)
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/"
    print(f"音乐下载器 网页模式已启动：{url}")
    print("按 Ctrl+C 退出")
    if open_browser:
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:                              # noqa: BLE001
            pass
    srv.serve_forever()


# ============================================================ 原生窗口

def run_window(hidden=False, pending=None):
    """hidden=True 时窗口不显示（扩展通过 musicdl:// 静默拉起的情形）。
    pending=(song_id, silent) 表示启动后立刻开始这个下载。"""
    import webview
    BUS.mode = "webview"
    start_bridge(API)
    window = webview.create_window(
        "音乐下载器", str(UI_DIR / "index.html"),
        js_api=API, width=1080, height=760, min_size=(880, 600),
        background_color="#FCFCFD", text_select=True,
        hidden=bool(hidden))
    BUS.window = window

    def boot():
        time.sleep(1.2)
        if pending:
            sid = pending[0]
            try:
                r = API.start_download({"id": str(sid)}, from_bridge=True)
                print(f"[protocol] 自动下载 {sid}: {r}", flush=True)
                if not r.get("ok"):
                    BUS.show_window()          # 没启动起来就让用户看到原因
            except Exception as e:              # noqa: BLE001
                print(f"[protocol] 自动下载失败：{e}", flush=True)
                BUS.show_window()
    threading.Thread(target=boot, daemon=True).start()

    webview.start()
    return 0


def run_selftest():
    """无头自检：真开一次原生窗口，验证 JS↔Python 双向桥、事件推送、
    以及真实搜索能否在界面里渲染出结果。用于打包后回归测试。"""
    import webview
    BUS.mode = "webview"
    window = webview.create_window(
        "音乐下载器 · 自检", str(UI_DIR / "index.html"), js_api=API,
        width=1080, height=760, background_color="#FCFCFD")
    BUS.window = window
    out = {}

    def probe():
        time.sleep(2.5)
        try:
            out["load"] = window.evaluate_js(
                "document.querySelector('.brand-name')?.textContent")
            out["href"] = window.evaluate_js("location.href")
            out["isServe"] = window.evaluate_js("!!window.__MODE_SERVE__")
            out["chip"] = window.evaluate_js(
                "document.querySelector('#sourceText')?.textContent")
            # Python → JS：桥接调用能否返回
            out["bridge"] = window.evaluate_js(
                "window.pywebview.api.hello().then(r => { window.__t = r; "
                "return 'ok' })")
            time.sleep(1.5)
            out["hello"] = window.evaluate_js("JSON.stringify(window.__t || null)")
            # JS → Python 事件推送：跑一次真实搜索
            window.evaluate_js(
                "document.querySelector('#q').value='永世のクレイドル 鈴華ゆう子';"
                "doSearch()")
            for _ in range(30):
                time.sleep(1)
                n = window.evaluate_js("document.querySelectorAll('.result').length")
                if n:
                    break
            out["results"] = n
            out["first"] = window.evaluate_js(
                "document.querySelector('.result .result-title .t')?.textContent")
            out["coverLoaded"] = window.evaluate_js(
                "(function(){const i=document.querySelector('.result img.cover');"
                "return i ? (i.complete && i.naturalWidth>0) : false})()")
            out["straySvg"] = window.evaluate_js(
                "document.querySelectorAll('.result > path, .result > circle').length")
            out["jsErrors"] = window.evaluate_js("JSON.stringify(window.__errs||[])")
        except Exception as e:                         # noqa: BLE001
            out["error"] = f"{type(e).__name__}: {e}"
        finally:
            # 核心项：窗口起来了、桥接通了、模式判定对、没有 JS 报错
            core = (out.get("load") == "音乐下载器" and out.get("isServe") is False
                    and bool(out.get("hello")) and not out.get("straySvg")
                    and out.get("jsErrors") in ("[]", None)
                    and not out.get("error"))
            # 联网项：真实搜索能否渲染（网络抖动不算失败）
            online = bool(out.get("results")) and bool(out.get("coverLoaded"))
            ok = bool(core and online)
            report = {"result": "PASS" if ok else ("PARTIAL" if core else "FAIL"),
                      "core": bool(core), "online": bool(online),
                      "detail": out, "version": VERSION,
                      "frozen": bool(getattr(sys, "frozen", False))}
            line = "SELFTEST " + json.dumps(report, ensure_ascii=False)
            try:
                print(line, flush=True)
            except Exception:                          # noqa: BLE001
                pass
            try:                                       # windowed exe 没有 stdout
                (M.APP_DIR / "selftest.json").write_text(
                    json.dumps(report, ensure_ascii=False, indent=2),
                    encoding="utf-8")
            except Exception:                          # noqa: BLE001
                pass
            try:
                window.destroy()
            except Exception:                          # noqa: BLE001
                pass

    threading.Thread(target=probe, daemon=True).start()
    webview.start()
    return 0


# ============================================================ 入口

def main():
    ap = argparse.ArgumentParser(description="音乐下载器 桌面版")
    ap.add_argument("--serve", nargs="?", const=8765, type=int,
                    help="以本地网页方式运行，可指定端口")
    ap.add_argument("--no-open", action="store_true",
                    help="网页模式启动时不自动打开浏览器")
    ap.add_argument("--selftest", action="store_true",
                    help="开一次窗口做端到端自检后退出（打包回归用）")
    # 浏览器扩展会通过 musicdl://... 把歌递进来，argparse 不认这种参数
    args, _unknown = ap.parse_known_args()

    req = parse_musicdl_url(sys.argv[1:])

    # 只打开一个文件夹：不起窗口、不开接口，打开就退出
    if req and req.get("action") == "openfolder":
        target = req.get("path") or ""
        try:
            p = Path(target)
            if p.is_dir():
                os.startfile(str(p))                # noqa: S606
                return 0
            print(f"[protocol] 目录不存在：{target}", flush=True)
            return 1
        except Exception as e:                      # noqa: BLE001
            print(f"[protocol] 打开目录失败：{e}", flush=True)
            return 1

    if req and req.get("action") == "download":
        register_protocol()
        print(f"[protocol] 收到扩展请求：id={req['song_id']} "
              f"silent={req.get('silent')} dir={req.get('out_dir') or '(未指定)'}",
              flush=True)
        apply_output_dir(req.get("out_dir") or "")
        return run_window(hidden=bool(req.get("silent")),
                          pending=(req["song_id"], bool(req.get("silent"))))

    if req and req.get("action") == "show":
        register_protocol()
        print("[protocol] 收到 show 请求", flush=True)
        if ask_existing_show():
            return 0
        return run_window()

    if args.selftest:
        return run_selftest()
    if args.serve:
        run_serve(args.serve, open_browser=not args.no_open)
        return 0

    # 已经有实例在跑（可能是扩展静默拉起来、窗口隐藏着）→ 把它叫出来
    if ask_existing_show():
        print("[protocol] 已有实例在运行，已把它的窗口显示出来")
        return 0

    register_protocol()
    return run_window()


if __name__ == "__main__":
    sys.exit(main() or 0)
