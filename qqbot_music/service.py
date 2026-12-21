"""HTTP 唱歌服务，给聊天机器人调（任何框架都行，只要能发 HTTP）。

  GET  /ping                           → ok
  GET  /find?title=歌名&artist=歌手      → {"status": "ready"/"learning"/"failed"/"unknown", "id", "title", "artist", "lyrics", "error"}
  GET  /random?lang=zh|ja&artist=歌手    → 会唱的歌里随机挑一首，格式同 /find
  POST /learn {"title", "artist"}       → 不会就在后台学（子进程：搜索 → 下载 → 整首分离 → 定副歌），马上返回状态
  POST /sing  {"id", "full": false}     → audio/wav；默认只唱副歌
  POST /add   {"path", "title", "artist"} → 导入本机的音频文件，后台学（不联网下载），状态同 /learn
  POST /library/learn              → multipart/form-data：file=音频文件、title=歌名、artist=歌手（可选）；
                                     存 uploads/ 后按 /add 学，马上返回状态；同内容已会的直接给信息
  GET  /learning                       → {"learning": [歌名], "failed": {歌名: 原因}}（管理页用）
  POST /reload                         → 音色录音换了，重新算参考音（管理页用）
  POST /cover {"path", "name"}         → 本机一个音频文件整首翻唱（不进曲库），后台做，马上返回 {"id"}；
  POST /cover {"id"}                   → 曲库里会唱的歌整首翻唱（用分离好的音轨，不用再分离），同上；
                                         进度和结果在曲库目录 covers/<id>.json、covers/<id>.wav
  POST /tts   {"text"}                 → audio/wav：用音色录音克隆的声音念这段字（Qwen3-TTS），响应头 X-TTS-Mode: icl / xvec
  GET  /library/songs                  → {"songs": [基础信息…], "total": N}：曲库整体状态，可按 q/lang/status 过滤
  GET  /library/sing?id=歌曲id&full=1   → 和 /sing 一样唱一首，参数走 query；浏览器和 audio 标签可以直接用

一次只用一个模型，其他请求排队。显存小于 8G 时换声、说话克隆、分离轮流占显存：要用哪个先卸掉别的，下次用到再加载。
闲置 [service] idle_minutes 分钟自己退出。
"""

import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from . import config
from .library import Library, language, norm

MAX_UPLOAD = 200 * 2**20  # 和管理页 admin.py 的 MAX_UPLOAD 一致
AUDIO_EXTS = (".mp3", ".m4a", ".flac", ".wav", ".ogg", ".aac", ".opus", ".webm", ".mp4")  # 和 admin.py save_upload 的白名单一致


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def free_ports(ports: list[int]) -> None:
    """结束监听这些端口的进程（比如同卡上的 TTS 服务），给换声让显存。"""
    for port in ports:
        if os.name == "nt":
            out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, encoding="utf-8", errors="ignore").stdout
            for line in out.splitlines():
                p = line.split()
                if len(p) >= 5 and p[1].endswith(f":{port}") and p[3] == "LISTENING":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", p[4]], capture_output=True)
                    log(f"结束端口 {port} 上的进程 {p[4]}")
        else:
            subprocess.run(["fuser", "-k", f"{port}/tcp"], capture_output=True)


# ── 学习状态 ─────────────────────────────────────────

class _Learning:
    """本进程内学歌的进度：norm(歌名) → {status, title, error}。

    status 取值 learning / failed / ready；ready 只是学习线程结束后的标记，
    查询一首歌会不会唱以曲库为准（见 Service.status）。"""

    def __init__(self):
        self._items: dict[str, dict] = {}

    def start(self, title: str) -> None:
        key = norm(title)
        self._items[key] = {"status": "learning", "title": title, "error": ""}

    def finish(self, title: str, ok: bool, error: str = "") -> None:
        self._items[norm(title)]["status"] = "ready" if ok else "failed"
        self._items[norm(title)]["error"] = "" if ok else error

    def status_of(self, title: str) -> str | None:
        item = self._items.get(norm(title))
        return item["status"] if item else None

    def any_learning(self) -> bool:
        return any(v["status"] == "learning" for v in self._items.values())

    def state(self) -> dict:
        """管理页 /learning 的格式：learning 是歌名列表，failed 是 歌名 → 原因。"""
        return {
            "learning": [v["title"] for v in self._items.values() if v["status"] == "learning"],
            "failed": {v["title"]: v["error"] for v in self._items.values() if v["status"] == "failed"},
        }


# ── GPU 资源 ─────────────────────────────────────────

class _Gpu:
    """换声和说话克隆两个模型的懒加载与卸载。

    显存小于 8G 时装不下两个，要用哪个先卸掉别的；加载前顺手结束
    free_ports 里配置的端口上的进程（比如同卡上的其他 TTS 服务）。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.converter = None
        self.tts = None
    @staticmethod
    def _small_gpu() -> bool:
        import torch
        return torch.cuda.is_available() and torch.cuda.get_device_properties(0).total_memory < 8 * 2**30

    def _drop(self, *names: str) -> None:
        names = [n for n in names if getattr(self, n) is not None]
        if not names or not self._small_gpu():
            return
        import gc
        import torch
        for n in names:
            setattr(self, n, None)
        gc.collect()
        torch.cuda.empty_cache()
        label = {"converter": "换声", "tts": "说话克隆"}
        log("显存不够同时放，先卸掉" + "、".join(label[n] for n in names) + "模型")

    def converter_for(self):
        if self.converter is None:
            self._drop("tts")
            free_ports(self.cfg.service.free_ports)
            from .convert import Converter
            log(f"加载换声模型（{self.cfg.convert.backend}）")
            self.converter = Converter(self.cfg)
        return self.converter

    def tts_for(self):
        if self.tts is None:
            self._drop("converter")
            free_ports(self.cfg.service.free_ports)
            from .tts import TTS
            log("加载说话克隆模型（Qwen3-TTS）")
            self.tts = TTS(self.cfg)
        return self.tts

    def unload(self) -> None:
        """分离在子进程里跑，先把本进程占的显存让出来。"""
        self._drop("converter", "tts")

    def reset_reference(self, reference: str) -> None:
        """管理页换了音色录音（或录音文字）：已加载的模型重新算参考音（没加载的下次加载时自然用新的）。"""
        if self.converter is not None:
            self.converter.set_reference(reference)
        if self.tts is not None:
            self.tts.reset_reference()
        log("音色录音换了，已重新加载")


# ── 翻唱任务 ─────────────────────────────────────────

class _Covers:
    """整首翻唱：后台线程做，进度和结果写在曲库目录 covers/<id>.json、covers/<id>.wav。

    status 依次 queued → separating（仅上传文件的路径要）→ converting → done / failed。
    服务重启时把没做完的标成 failed，不然管理页一直显示在做。"""

    def __init__(self, cfg, lib: Library, gpu: _Gpu, lock: threading.Lock, on_finish=None):
        self.cfg = cfg
        self.lib = lib
        self.gpu = gpu
        self.lock = lock
        self.on_finish = on_finish
        self.running_count = 0
        self._mark_stale()

    # ── 元数据文件 ────────────────────────────────────

    def _covers_dir(self) -> str:
        d = os.path.join(self.lib.dir, "covers")
        os.makedirs(d, exist_ok=True)
        return d

    def _meta(self, cid: str, **fields) -> None:
        p = os.path.join(self._covers_dir(), cid + ".json")
        meta = {}
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                meta = json.load(f)
        meta.update(fields)
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False)
        os.replace(p + ".tmp", p)

    def _mark_stale(self) -> None:
        d = os.path.join(self.lib.dir, "covers")
        for f in os.listdir(d) if os.path.isdir(d) else []:
            if f.endswith(".json"):
                with open(os.path.join(d, f), encoding="utf-8") as fh:
                    meta = json.load(fh)
                if meta.get("status") in ("queued", "separating", "converting"):
                    self._meta(f[:-5], status="failed", error="服务中途退出了，重新上传再试")

    # ── 任务入口 ──────────────────────────────────────

    def cover(self, path: str, name: str) -> dict:
        if not os.path.isfile(path):
            return {"error": "文件不存在"}
        return self._new(name or os.path.basename(path), self._cover_file, path)

    def cover_song(self, sid: str) -> dict:
        e = self.lib.load().get(sid)
        if not e or e.get("status") != "ready":
            return {"error": f"曲库里没有会唱的 {sid}"}
        name = e["title"] + (f" - {e['artist']}" if e.get("artist") else "")
        return self._new(name, self._cover_song, sid, sid=sid)

    def _new(self, name: str, job, arg: str, **meta) -> dict:
        cid = time.strftime("%Y%m%d_%H%M%S") + f"_{random.randint(100, 999)}"
        self._meta(cid, name=name, status="queued", error="", created=time.time(), **meta)
        self.running_count += 1
        threading.Thread(target=self._run, args=(cid, job, arg), daemon=True).start()
        return {"id": cid}

    def running(self) -> int:
        return self.running_count

    # ── 后台执行 ──────────────────────────────────────

    def _run(self, cid: str, job, arg: str) -> None:
        t = time.time()
        try:
            with self.lock:
                duration = job(cid, arg)
            self._meta(cid, status="done", seconds=round(time.time() - t), duration=duration)
            log(f"整首翻唱 {cid} 做好了，用时 {time.time() - t:.0f}s")
        except Exception as ex:
            self._meta(cid, status="failed", error=f"{type(ex).__name__}: {ex}"[:300])
            log(f"整首翻唱 {cid} 失败：{ex}")
        finally:
            self.running_count -= 1
            if self.on_finish is not None:
                self.on_finish()

    def _cover_song(self, cid: str, sid: str) -> float:
        """曲库里的歌：音轨已经分离好，直接整首换声（结果也进唱过的缓存，QQ 里要整首能直接用）。"""
        import soundfile as sf
        from .sing import sing
        self._meta(cid, status="converting")
        data = sing(self.cfg, self.gpu.converter_for(), sid, full=True)
        out = os.path.join(self._covers_dir(), cid + ".wav")
        with open(out, "wb") as f:
            f.write(data)
        return round(sf.info(out).duration, 1)

    def _cover_file(self, cid: str, path: str) -> float:
        """上传的文件：先分离（子进程），再换声、混音。"""
        import tempfile
        import soundfile as sf
        from .post import finish
        self.gpu.unload()
        self._meta(cid, status="separating")
        tmp = tempfile.mkdtemp(prefix="qqbot_music_cover_")
        r = subprocess.run([sys.executable, "-m", "qqbot_music", "separate", path, tmp], cwd=config.ROOT,
                           env={**os.environ, "PYTHONUTF8": "1"}, capture_output=True, text=True, encoding="utf-8", errors="ignore")
        if r.returncode != 0:
            raise RuntimeError("分离失败：" + (r.stdout + r.stderr).strip()[-300:])
        self._meta(cid, status="converting")
        vocal = sf.read(os.path.join(tmp, "vocals.flac"), dtype="float32")[0]
        inst = sf.read(os.path.join(tmp, "instrumental.flac"), dtype="float32")[0].T
        converted, _ = self.gpu.converter_for()(vocal)
        out = finish(converted, vocal, inst, 44100, self.cfg)
        sf.write(os.path.join(self._covers_dir(), cid + ".wav"), out.T, 44100, subtype="PCM_16")
        for f in os.listdir(tmp):
            os.remove(os.path.join(tmp, f))
        os.rmdir(tmp)
        return round(len(vocal) / 44100, 1)


# ── 请求处理 ─────────────────────────────────────────

@dataclass
class _Response:
    body: bytes
    content_type: str
    status: int = 200
    headers: dict = field(default_factory=dict)


@dataclass
class _Ctx:
    query: dict = field(default_factory=dict)  # GET 的查询参数
    body: dict = field(default_factory=dict)   # POST 已解析的 JSON
    fields: dict = field(default_factory=dict)  # POST multipart 的文本字段
    file: tuple = ("", "")                      # POST multipart 的 (临时文件路径, 原始文件名)


def _read_multipart(rfile, content_length: int, max_bytes: int, boundary: str) -> tuple[dict, str, str]:
    """解析 multipart/form-data 请求体：文本字段进 dict，名为 file 的部分写临时文件。

    返回 (文本字段, 临时文件路径, 原始文件名)；没有 file 部分时路径为空字符串。
    失败或超限抛 ValueError，消息直接给用户。"""
    if content_length <= 0:
        raise ValueError("文件为空或超过 200MB")
    # 音频内容里也有 --，按完整的 \r\n--boundary 匹配才不会切错
    delim = b"\r\n--" + boundary.encode()
    fields: dict[str, str] = {}
    tmp_path, tmp_file = "", None
    fname = ""
    buf = b""
    total = 0
    head = b""
    cur_name = ""
    in_head = True
    body_done = False
    first_file = False

    while total < content_length and not body_done:
        chunk = rfile.read(min(65536, content_length - total))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            if tmp_file is not None:
                tmp_file.close()
                os.remove(tmp_path)
            raise ValueError("文件为空或超过 200MB")
        buf += chunk
        while not body_done:
            if in_head:
                end = buf.find(b"\r\n\r\n")
                if end < 0:
                    head += buf
                    buf = b""
                    break  # 头部跨块，等下一块
                head += buf[:end]
                buf = buf[end + 4:]
                in_head = False
                head_s = head.decode("utf-8", "replace")
                disp = next((l for l in head_s.splitlines() if l.lower().startswith("content-disposition")), "")
                name_m = re.search(r'name="([^"]*)"', disp)
                cur_name = name_m.group(1) if name_m else ""
                file_m = re.search(r'filename="([^"]*)"', disp)
                ext_m = re.search(r"filename\*=([^']*)'[^']*'?([^\";\r\n]+)", disp)
                if file_m:
                    part_fname = unquote(file_m.group(1))
                elif ext_m:
                    part_fname = unquote(ext_m.group(2))
                else:
                    part_fname = ""
                head = b""
                # 多个 file 部分取第一个
                if cur_name == "file" and part_fname and not tmp_path:
                    fname = part_fname
                    first_file = True
                    fd, tmp_path = tempfile.mkstemp(prefix="qqbot_music_upload_")
                    tmp_file = os.fdopen(fd, "wb")
                else:
                    first_file = False
                continue
            cut = buf.find(delim)
            if cut < 0:
                break  # 内容跨块，等下一块
            body = buf[:cut]
            buf = buf[cut + len(delim):]
            if buf.startswith(b"--"):
                buf = b""
                body_done = True
            if cur_name == "file" and tmp_file is not None and first_file:
                tmp_file.write(body)
            elif cur_name and cur_name != "file":
                fields[cur_name] = body.decode("utf-8", "replace")
            in_head = True
    if not body_done:
        # 有的客户端不发结束分隔 --boundary--，把剩下的尾部收掉
        if cur_name == "file" and tmp_file is not None:
            tmp_file.write(buf)
        elif cur_name and cur_name != "file" and buf:
            fields[cur_name] = buf.decode("utf-8", "replace")
    if tmp_file is not None:
        tmp_file.close()
    if total < content_length:
        if tmp_path:
            os.remove(tmp_path)
        raise ValueError("上传中断：body 没收完")
    if not fields and not tmp_path:
        raise ValueError("body 不是合法的 multipart")
    return fields, tmp_path, fname

ROUTES: dict[tuple[str, str], object] = {}


def _route(method: str, path: str):
    def deco(fn):
        ROUTES[(method, path)] = fn
        return fn
    return deco


def _json_response(obj: dict, code: int = 200) -> _Response:
    return _Response(json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8", code)


def _err_response(ex: Exception, code: int = 500) -> _Response:
    return _json_response({"error": f"{type(ex).__name__}: {ex}"[:300]}, code)


@_route("GET", "/ping")
def _h_ping(svc, ctx: _Ctx) -> _Response:
    return _Response(b"ok", "text/plain")


@_route("GET", "/find")
def _h_find(svc, ctx: _Ctx) -> _Response:
    return _json_response(svc.status(ctx.query.get("title", ""), ctx.query.get("artist", "")))


@_route("GET", "/random")
def _h_random(svc, ctx: _Ctx) -> _Response:
    return _json_response(svc.random(ctx.query.get("lang", ""), ctx.query.get("artist", "")))


@_route("GET", "/learning")
def _h_learning(svc, ctx: _Ctx) -> _Response:
    return _json_response(svc.learning_state())


@_route("POST", "/learn")
def _h_learn(svc, ctx: _Ctx) -> _Response:
    return _json_response(svc.learn(str(ctx.body.get("title", "")).strip(), str(ctx.body.get("artist", "")).strip()))


@_route("POST", "/add")
def _h_add(svc, ctx: _Ctx) -> _Response:
    return _json_response(svc.add(str(ctx.body.get("path", "")), str(ctx.body.get("title", "")).strip(),
                                  str(ctx.body.get("artist", "")).strip()))


@_route("POST", "/library/learn")
def _h_library_learn(svc, ctx: _Ctx) -> _Response:
    try:
        return _json_response(svc.upload_learn(ctx.fields, ctx.file[0], ctx.file[1]))
    except ValueError as ex:
        return _json_response({"error": str(ex)}, 400)


@_route("POST", "/sing")
def _h_sing(svc, ctx: _Ctx) -> _Response:
    sid = str(ctx.body.get("id", ""))
    if svc.lib.load().get(sid, {}).get("status") != "ready":
        return _json_response({"error": f"曲库里没有会唱的 {sid}"}, 400)
    try:
        audio = svc.sing(sid, bool(ctx.body.get("full")))
    except Exception as ex:  # 唱失败告诉调用方，服务本身不退
        return _err_response(ex)
    return _Response(audio, "audio/wav")


@_route("POST", "/cover")
def _h_cover(svc, ctx: _Ctx) -> _Response:
    if ctx.body.get("id"):
        return _json_response(svc.cover_song(str(ctx.body["id"])))
    return _json_response(svc.cover(str(ctx.body.get("path", "")), str(ctx.body.get("name", "")).strip()))


@_route("POST", "/tts")
def _h_tts(svc, ctx: _Ctx) -> _Response:
    from .tts import available
    text = str(ctx.body.get("text", "")).strip()
    if not text or len(text) > svc.cfg.tts.max_chars:
        return _json_response({"error": f"文字要在 1–{svc.cfg.tts.max_chars} 个字之间"}, 400)
    if not available(svc.cfg):
        return _json_response({"error": "没有说话克隆模型（重新双击 安装.bat 会补下）"}, 400)
    if not os.path.isfile(svc.cfg.voice.reference):
        return _json_response({"error": "还没有音色录音"}, 400)
    try:
        audio, mode = svc.say(text)
    except Exception as ex:
        return _err_response(ex)
    return _Response(audio, "audio/wav", headers={"X-TTS-Mode": mode})


@_route("POST", "/reload")
def _h_reload(svc, ctx: _Ctx) -> _Response:
    svc.reload_voice()
    return _json_response({"ok": True})


@_route("GET", "/library/songs")
def _h_library_songs(svc, ctx: _Ctx) -> _Response:
    """曲库整体状态：每首歌的基础信息和唱过的缓存标志，可按 q/lang/status 过滤。"""
    return _json_response(svc.get_library_songs(ctx.query.get("q", ""), ctx.query.get("lang", ""), ctx.query.get("status", "")))


@_route("GET", "/library/sing")
def _h_library_sing(svc, ctx: _Ctx) -> _Response:
    """和 /sing 一样唱一首，参数走 query：?id=歌曲id&full=1（默认只唱副歌）。"""
    sid = ctx.query.get("id", "")
    if svc.lib.load().get(sid, {}).get("status") != "ready":
        return _json_response({"error": f"曲库里没有会唱的 {sid}"}, 400)
    try:
        audio = svc.sing(sid, ctx.query.get("full", "") in ("1", "true"))
    except Exception as ex:  # 唱失败告诉调用方，服务本身不退
        return _err_response(ex)
    return _Response(audio, "audio/wav")


class Service:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lib = Library(cfg)
        self.lock = threading.Lock()  # 一次只用一个 GPU 任务（唱或学）
        self._learning = _Learning()
        self._gpu = _Gpu(cfg)
        self._covers = _Covers(cfg, self.lib, self._gpu, self.lock, on_finish=self._touch)
        self.last_used = time.time()

    def _touch(self) -> None:
        self.last_used = time.time()

    # 兼容旧属性名：外部（管理页、脚本）按名字读这些

    @property
    def converter(self):
        return self._gpu.converter

    @property
    def tts(self):
        return self._gpu.tts

    @property
    def learning(self) -> dict[str, str]:
        return {k: v["status"] for k, v in self._learning._items.items()}

    @property
    def errors(self) -> dict[str, str]:
        return {k: v["error"] for k, v in self._learning._items.items() if v["error"]}

    @property
    def titles(self) -> dict[str, str]:
        return {k: v["title"] for k, v in self._learning._items.items()}

    @property
    def covers_running(self) -> int:
        return self._covers.running()

    # ── 查询与学习 ────────────────────────────────────

    def entry(self, sid: str) -> dict:
        e = self.lib.load()[sid]
        return {"status": "ready", "id": sid, "title": e["title"], "artist": e["artist"], "lyrics": e.get("lyrics", [])}

    def status(self, title: str, artist: str = "") -> dict:
        sid = self.lib.find(title, artist)
        if sid and self.lib.load()[sid]["status"] == "ready":
            return self.entry(sid)
        st = self._learning.status_of(title)
        if st == "learning" or sid and self.lib.load()[sid]["status"] == "pending":
            return {"status": "learning"}
        if st == "failed":
            return {"status": "failed", "error": self.errors.get(norm(title), "")}
        return {"status": "unknown"}

    def random(self, lang: str = "", artist: str = "") -> dict:
        songs = self.lib.ready(lang, artist)
        return self.entry(random.choice(songs)) if songs else {"status": "unknown"}

    def get_library_songs(self, q: str = "", lang: str = "", status: str = "") -> dict:
        """曲库整体状态：基础信息加唱过的缓存标志，q/lang/status 都可选，同时给则都要满足。

        q 按空白拆成关键字，任一关键字命中任一字段（id、歌名、歌手、source 的文件名）就返回；
        字段之间不拼接，避免串字误命中。"""
        from .sing import cache_key  # sing 会连带导入 post/librosa，用到再导
        ck = cache_key(self.cfg)
        keywords = [w for w in (norm(x) for x in q.split()) if w]
        sung_dir = os.path.join(self.lib.dir, "sung")
        out = []
        for sid, e in self.lib.load().items():
            lang_of = language(e)
            if lang and lang_of != lang:
                continue
            if status and e.get("status", "") != status:
                continue
            if keywords:
                source = e.get("source", "")
                filename = os.path.basename(source.split("?", 1)[0])  # URL 带查询参数时只取路径部分
                fields = [norm(x) for x in (sid, e.get("title", ""), e.get("artist", ""), filename)]
                if not any(kw in f for kw in keywords for f in fields):
                    continue
            out.append({
                "id": sid,
                "title": e.get("title", ""),
                "artist": e.get("artist", ""),
                "status": e.get("status", ""),
                "duration": e.get("duration"),
                "chorus": e.get("chorus"),
                "lang": lang_of,
                "sung": os.path.exists(os.path.join(sung_dir, f"{sid}_chorus_{ck}.wav")),
                "sung_full": os.path.exists(os.path.join(sung_dir, f"{sid}_full_{ck}.wav")),
                "error": e.get("error", ""),
            })
        return {"songs": out, "total": len(out)}

    def song_files(self, sid: str) -> dict:
        """一首歌相关的实际文件位置，给内部操作用；不存在的是 None / 空列表。"""
        stems = self.lib.stem_dir(sid)
        cover_dir = os.path.join(self.lib.dir, "covers")
        covers = []
        for f in os.listdir(cover_dir) if os.path.isdir(cover_dir) else []:
            if not f.endswith(".json"):
                continue
            with open(os.path.join(cover_dir, f), encoding="utf-8") as fh:
                if json.load(fh).get("sid") != sid:
                    continue
            wav = os.path.join(cover_dir, f[:-5] + ".wav")
            if os.path.exists(wav):  # 排队中和失败的翻唱还没有 wav
                covers.append(wav)
        vocals = os.path.join(stems, "vocals.flac")
        instrumental = os.path.join(stems, "instrumental.flac")
        return {
            "audio": self.lib.audio_path(sid),
            "vocals": vocals if os.path.exists(vocals) else None,
            "instrumental": instrumental if os.path.exists(instrumental) else None,
            "covers": covers,
        }

    def learn(self, title: str, artist: str = "") -> dict:
        st = self.status(title, artist)
        if st["status"] in ("unknown", "failed") and title:  # 上次学不会的，再点就再学一次
            self._start(title, artist, ["learn", title, artist])
            st = {"status": "learning"}
        return st

    def add(self, path: str, title: str, artist: str = "") -> dict:
        """导入本地音频：同样放后台子进程学，和学歌共用一把锁。"""
        if not (title and os.path.isfile(path)):
            return {"status": "failed", "error": "要有歌名和存在的音频文件"}
        if self._learning.status_of(title) != "learning":
            self._start(title, artist, ["add", path, title, artist])
        return {"status": "learning"}

    def upload_learn(self, fields: dict, path: str, name: str) -> dict:
        """multipart 上传的学歌入口：同内容已会的直接给信息，否则存 uploads/ 后走 add。"""
        import hashlib
        title = str(fields.get("title", "")).strip()
        artist = str(fields.get("artist", "")).strip()
        try:
            if not (title and path and os.path.isfile(path)):
                raise ValueError("要有歌名和音频文件")
            ext = os.path.splitext(name)[1].lower()
            if ext not in AUDIO_EXTS:
                raise ValueError(f"只收音频文件（{' / '.join(e.lstrip('.') for e in AUDIO_EXTS)}）")
            h = hashlib.md5()
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            sid = "local_" + h.hexdigest()[:10]  # 和 Library.add 的 sid 算法一致
            e = self.lib.load().get(sid)
            if e and e.get("status") == "ready":
                return self.entry(sid)
            d = os.path.join(self.lib.dir, "uploads")
            os.makedirs(d, exist_ok=True)
            for f in os.listdir(d):  # 学完就复制进 audio/ 了，上传的原件留一天
                p = os.path.join(d, f)
                if time.time() - os.path.getmtime(p) > 86400:
                    os.remove(p)
            safe = re.sub(r"[^\w.-]+", "_", os.path.splitext(name)[0])[:60]
            saved = os.path.join(d, f"{int(time.time())}_{safe}{ext}")
            shutil.move(path, saved)
            return self.add(saved, title, artist)
        finally:
            if path and os.path.exists(path):
                os.remove(path)  # move 成功后 path 已不在；这里只清失败和短路路径的临时文件

    def learning_state(self) -> dict:
        return self._learning.state()

    def _start(self, title: str, artist: str, cmd: list[str]) -> None:
        self._learning.start(title)
        threading.Thread(target=self._learn_bg, args=(title, artist, cmd), daemon=True).start()

    def _learn_bg(self, title: str, artist: str, cmd: list[str]) -> None:
        """子进程学：分离器和换声后端的代码有同名包，不能放一个进程里。"""
        with self.lock:
            self._gpu.unload()
            env = {**os.environ, "PYTHONUTF8": "1"}
            r = subprocess.run([sys.executable, "-m", "qqbot_music", *cmd],
                               cwd=config.ROOT, env=env,
                               capture_output=True, text=True, encoding="utf-8", errors="ignore")
            self.last_used = time.time()
        sid = self.lib.find(title, artist)
        ok = bool(sid) and self.lib.load()[sid]["status"] == "ready"
        if ok:
            self._learning.finish(title, True)
            log(f"学「{title}」：会了")
        else:
            e = self.lib.load().get(sid, {}) if sid else {}
            error = e.get("error") or (r.stdout + r.stderr).strip()[-300:]
            self._learning.finish(title, False, error)
            log(f"学「{title}」：失败 {error}")

    # ── 唱与说 ────────────────────────────────────────

    def sing(self, sid: str, full: bool) -> bytes:
        from .sing import sing
        with self.lock:
            try:
                t = time.time()
                data = sing(self.cfg, self._gpu.converter_for(), sid, full)
                log(f"唱 {sid}{'（整首）' if full else ''}，用时 {time.time() - t:.0f}s")
                return data
            finally:
                self.last_used = time.time()

    def say(self, text: str) -> tuple[bytes, str]:
        with self.lock:
            try:
                t = time.time()
                data, mode = self._gpu.tts_for()(text)
                log(f"说话克隆 {len(text)} 字（{mode}），用时 {time.time() - t:.0f}s")
                return data, mode
            finally:
                self.last_used = time.time()

    def reload_voice(self) -> None:
        with self.lock:
            self._gpu.reset_reference(self.cfg.voice.reference)

    # ── 整首翻唱 ──────────────────────────────────────

    def cover(self, path: str, name: str) -> dict:
        return self._covers.cover(path, name)

    def cover_song(self, sid: str) -> dict:
        return self._covers.cover_song(sid)


def make_handler(svc: Service):
    class Handler(BaseHTTPRequestHandler):
        def _write(self, resp: _Response) -> None:
            self.send_response(resp.status)
            self.send_header("Content-Type", resp.content_type)
            self.send_header("Content-Length", str(len(resp.body)))
            for k, v in resp.headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(resp.body)

        def _not_found(self) -> None:
            self._write(_Response(b"", "text/plain", 404))

        def do_GET(self) -> None:
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            fn = ROUTES.get(("GET", u.path))
            if fn is None:
                return self._not_found()
            self._write(fn(svc, _Ctx(query=q)))

        def do_POST(self) -> None:
            u = urlparse(self.path)
            ctype = self.headers.get("Content-Type", "")
            if ctype.startswith("multipart/form-data"):
                return self._post_multipart(u.path, ctype)
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            except ValueError:
                return self._write(_json_response({"error": "body 要是 JSON"}, 400))
            fn = ROUTES.get(("POST", u.path))
            if fn is None:
                return self._not_found()
            self._write(fn(svc, _Ctx(body=body)))

        def _post_multipart(self, path: str, ctype: str) -> None:
            boundary = (re.search(r'boundary="?([^";]+)', ctype) or [None, ""])[1]
            if not boundary:
                return self._write(_json_response({"error": "Content-Type 里要有 boundary"}, 400))
            raw = self.headers.get("Content-Length")
            if raw is None:
                return self._write(_json_response({"error": "要有 Content-Length"}, 400))
            try:
                n = int(raw)
            except ValueError:
                return self._write(_json_response({"error": "要有 Content-Length"}, 400))
            if n <= 0 or n > MAX_UPLOAD:
                return self._write(_json_response({"error": "文件为空或超过 200MB"}, 400))
            try:
                fields, tmp_path, filename = _read_multipart(self.rfile, n, MAX_UPLOAD, boundary)
            except ValueError as ex:
                return self._write(_json_response({"error": str(ex)}, 400))
            except OSError as ex:  # 传到一半连接断了
                return self._write(_json_response({"error": f"上传中断：{ex}"}, 400))
            fn = ROUTES.get(("POST", path))
            if fn is None:
                if tmp_path:
                    os.remove(tmp_path)
                return self._not_found()
            self._write(fn(svc, _Ctx(fields=fields, file=(tmp_path, filename))))

        def log_message(self, *args) -> None:
            pass

    return Handler


def serve(cfg) -> None:
    config.set_hf_cache(cfg)  # 先于任何 HF 包导入，见 config.set_hf_cache
    svc = Service(cfg)
    s = cfg.service
    server = ThreadingHTTPServer((s.host, s.port), make_handler(svc))

    def watch_idle() -> None:
        while s.idle_minutes:
            time.sleep(60)
            busy = svc.lock.locked() or svc._learning.any_learning() or svc._covers.running() > 0
            if not busy and time.time() - svc.last_used > s.idle_minutes * 60:
                log(f"闲置 {s.idle_minutes} 分钟，退出让出显存")
                server.shutdown()
                return

    threading.Thread(target=watch_idle, daemon=True).start()
    log(f"唱歌服务就绪：http://{s.host}:{s.port}")
    server.serve_forever()
