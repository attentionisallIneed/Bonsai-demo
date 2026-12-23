"""Serial, durable mode transitions for a single Windows GPU."""
import copy
import hashlib
import json
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone

from .machine import PRIMARY, ServiceUnavailable

MODES = ("inference", "image", "video", "music", "game", "idle")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Refused(Exception):
    def __init__(self, message, code="CONFLICT", status=409):
        super().__init__(message)
        self.code, self.status = code, status


def settings_for(data):
    if (not isinstance(data, dict) or set(data) != {"variant", "budget", "context", "temperature"}
            or data["variant"] not in ("Original", "Uncensored")
            or type(data["context"]) is not int or not 4096 <= data["context"] <= 131072
            or type(data["budget"]) is not int or not -1 <= data["budget"] <= 131072
            or type(data["temperature"]) not in (int, float) or not 0 <= data["temperature"] <= 2):
        raise Refused("推理配置无效。", "BAD_SETTINGS", 400)
    return dict(data)


def message(exc):
    return str(exc)[:350] if isinstance(exc, (RuntimeError, Refused)) else "本机状态检查失败，请检查进程、端口及本机日志。"


def count(value):
    known = type(value) is int and value >= 0
    return dict(known=known, count=value if known else None, uncertain=0 if known else 1)


class Controller:
    def __init__(self, machine, database, drain_seconds=120):
        self.m, self.drain_seconds = machine, drain_seconds
        self.workers = {"inference": machine.ai, "image": machine.image, "video": machine.h3}
        if hasattr(machine, "music"):
            self.workers["music"] = machine.music
        self.lock = threading.RLock()
        self.epoch = str(uuid.uuid4())
        self.db = sqlite3.connect(database, check_same_thread=False)
        self.db.execute("CREATE TABLE IF NOT EXISTS controller (id INTEGER PRIMARY KEY, state TEXT NOT NULL)")
        row = self.db.execute("SELECT state FROM controller WHERE id=1").fetchone()
        self.s = json.loads(row[0]) if row else dict(
            version=0, mode="idle", settings=machine.default, transitions={}, jobs={}, keys={},
            current=None, last_error=None)
        self.thread = None
        # Never replay external work after an interrupted handoff, even on a repeated HTTP request.
        if self.busy():
            self.current().update(state="failed", error="控制器已重启，请核对实际模式后重试。", updated_at=now())
            self.s["last_error"] = self.current()["error"]
        for j in self.s["jobs"].values():
            if j["state"] == "running":
                j.update(state="failed", error="上次提交结果未知，需核对 H3 成品，未自动重发。", updated_at=now())
                self.s["last_error"] = j["error"]
        self.fail_waiting("重启前未开始的任务未提交，请确认后重新排队。")
        self.commit()

    def commit(self):
        self.s["version"] += 1
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO controller VALUES(1,?)", (json.dumps(self.s),))

    def current(self):
        return self.s["transitions"].get(self.s["current"], {})

    def busy(self):
        return self.current().get("state") == "running"

    def jobs(self, state):
        return [j for j in self.s["jobs"].values() if j["state"] == state]

    def fail_waiting(self, reason):
        for job in self.jobs("queued"):
            job.update(state="failed", error=reason, updated_at=now())

    def inspect(self):
        observations = {mode: worker.observe() for mode, worker in self.workers.items()}
        active = [k for k, v in observations.items() if v["present"]]
        if len(active) > 1 or any(not observations[k]["managed"] for k in active):
            return "unknown", observations
        inactive = "game" if self.s["mode"] == "game" else "idle"
        if not active and self.s["mode"] == "music":
            used, total = self.m.vram()
            if used is None or total is None or used > 4096 or total - used < 12288:
                return "unknown", observations
        return (active[0] if active else inactive), observations

    def status(self):
        with self.lock:
            try:
                actual, workers = self.inspect()
                used, total = self.m.vram()
                ai, observed = workers["inference"], workers.get(actual, {})
                err = None
                if actual == "unknown":
                    err = "检测到未受管或冲突的模型服务，未接管进程。"
                elif self.s["mode"] != actual and not self.busy():
                    err = "实际运行情况与上次模式不一致，请确认后重新选择。"
            except Exception:
                actual, used, total, ai, observed = "unknown", None, None, {}, {}
                err = "无法核对进程状态，已暂停切换。"
            t = self.current()
            stamp = now()
            ready = (actual in ("game", "idle") or
                     (actual != "unknown" and observed.get("ready") is True))
            accepting = actual == "inference" and ready and ai.get("accepting") is True
            active = count(observed.get("in_flight") if actual not in ("game", "idle") else 0)
            local = dict(node=PRIMARY, accepting=accepting, ready=actual == "inference" and ready,
                         in_flight=count(ai.get("in_flight") if ai.get("present", True) else 0),
                         updated_at=stamp, stale_after_ms=5000, state_version=self.s["version"],
                         node_instance_id=ai.get("instance_id"))
            return dict(contract_version="0.1", role="living-controller", simulation=False,
                        supported_modes=list(MODES),
                        music_accepting=actual == "music" and ready and observed.get("accepting") is True,
                        music=observed.get("music"),
                        video_accepting=actual == "video" and ready and observed.get("accepting") is True,
                        video_job_auto_restore=False,
                        h3_requires_backup=False, warning=t.get("warning"),
                        image_accepting=actual == "image" and ready and observed.get("accepting") is True,
                        updated_at=stamp, stale_after_ms=5000,
                        gateway_epoch=self.epoch, node_instance_id=local["node_instance_id"],
                        state_version=self.s["version"], actual_mode=actual, desired_mode=t.get("desired_mode", actual),
                        transition_id=t.get("transition_id"), transition_state=t.get("state", "idle"),
                        transition_step=t.get("transition_step"), step=t.get("transition_step", "就绪"),
                        ready=ready, accepting=accepting, in_flight=active, last_error=self.s["last_error"] or err,
                        settings=ai.get("settings") or self.s["settings"], vram_used_mib=used, vram_total_mib=total,
                        queue=dict(source="living-controller", queued=len(self.jobs("queued")),
                                   running=len(self.jobs("running"))), nodes=[local])

    def resource(self, collection, rid):
        with self.lock:
            item = self.s[collection].get(rid)
            if not item:
                raise Refused("没有找到记录。", "NOT_FOUND", 404)
            return copy.deepcopy(item)

    def request(self, action, body, key, jid=None):
        with self.lock:
            if not isinstance(body, dict) or not key or len(key) > 128:
                raise Refused("需要 JSON 对象和 Idempotency-Key。", "BAD_REQUEST", 400)
            digest = hashlib.sha256(json.dumps([action, jid, body], sort_keys=True).encode()).hexdigest()
            prior = self.s["keys"].get(key)
            if prior:
                if prior["digest"] != digest:
                    raise Refused("请勿用同一操作编号发送不同指令。", "KEY_CONFLICT")
                return self.resource(prior["collection"], prior["id"])
            start = None
            collection = "jobs"
            if action == "cancel":
                j = self.resource("jobs", jid)
                if body or j["state"] != "queued":
                    raise Refused("只能取消尚未开始的排队任务。", "NOT_QUEUED")
                self.s["jobs"][jid].update(state="cancelled", updated_at=now())
                rid = jid
            elif action == "transitions":
                if self.busy() or self.jobs("running"):
                    raise Refused("已有切换或视频任务正在执行。", "BUSY")
                if (type(body.get("state_version")) is not int or body["state_version"] != self.s["version"]
                        or body.get("gateway_epoch", self.epoch) != self.epoch):
                    raise Refused("状态已变化，请刷新后重试。", "STALE_VERSION")
                target = body.get("desired_mode")
                if target not in MODES or set(body) - {"desired_mode", "state_version", "gateway_epoch", "settings"}:
                    raise Refused("无效的模式指令。", "INVALID_MODE", 400)
                if "settings" in body and target != "inference":
                    raise Refused("只能为推理模式指定配置。", "BAD_SETTINGS", 400)
                actual, snapshot = self.inspect()
                if target == "music" and (actual == "game" or "music" not in self.workers or self.jobs("queued")):
                    raise Refused("请先确认退出游戏并进入待机，或等待队列结束。")
                if actual == "music" and target != actual and snapshot[actual].get("in_flight") != 0:
                    raise Refused("音乐任务未结束。", "BUSY")
                if actual == "unknown":
                    raise Refused("存在未受管或冲突的服务，不能切换。", "DEPENDENCY_UNKNOWN", 503)
                cfg = settings_for(body.get("settings", self.s["settings"]))
                collection, start = "transitions", self.begin(target, cfg)
                rid = start
            elif action == "video-jobs":
                if set(body) != {"workflow_ref", "inputs_ref"} or any(type(v) is not str for v in body.values()):
                    raise Refused("请使用本机工作流和输入编号。", "BAD_VIDEO", 400)
                try:
                    self.m.h3.validate(body["workflow_ref"], body["inputs_ref"])
                except (ValueError, OSError, RuntimeError):
                    raise Refused("未找到可用的预设或输入。", "BAD_VIDEO", 400) from None
                actual, workers = self.inspect()
                if (self.busy() or actual in ("unknown", "game", "image", "music")
                        or any(v["present"] and (not v["ready"] or not v["accepting"]
                                                or v.get("in_flight") is None) for v in workers.values())):
                    raise Refused("当前状态不允许提交视频。", "MODE_NOT_ACCEPTING_VIDEO", 503)
                rid = str(uuid.uuid4())
                self.s["jobs"][rid] = dict(job_id=rid, state="queued", progress=None, created_at=now(),
                                           updated_at=now(), error=None, artifact_ref=None, **body)
                if not self.jobs("running"):
                    start = self.begin("video", self.s["settings"])
                self.s["jobs"][rid]["transition_id"] = self.s["current"]
            else:
                raise Refused("操作不存在。", "NOT_FOUND", 404)
            self.s["keys"][key] = dict(digest=digest, collection=collection, id=rid)
            self.commit()
            if start:
                self.thread = threading.Thread(target=self.run, args=(start,), name="mode-switch", daemon=True)
                self.thread.start()
            return self.resource(collection, rid)

    def begin(self, target, cfg):
        tid = str(uuid.uuid4())
        self.s["current"] = tid
        self.s["last_error"] = None
        self.s["transitions"][tid] = dict(transition_id=tid, desired_mode=target, settings=cfg,
            state="running", transition_step="检查本机状态", created_at=now(), updated_at=now(), error=None)
        return tid

    def step(self, label, **details):
        with self.lock:
            self.current().update(transition_step=label, updated_at=now(), **details)
            self.commit()

    def drain(self, service):
        deadline = time.monotonic() + self.drain_seconds
        while True:
            info = service.observe()
            if not info["managed"] or not info["present"] or info["accepting"] is not False:
                raise RuntimeError("无法确认停止接单，取消切换。")
            if type(info["in_flight"]) is int and info["in_flight"] == 0:
                return
            if time.monotonic() >= deadline:
                raise RuntimeError("等待在途任务超时，未强制中断。")
            time.sleep(.5)

    def check_backup(self, field, target):
        try:
            probe = self.m.backup(automatic=field != "backup_probe")
        except ServiceUnavailable as exc:
            if target not in ("image", "video", "music"):
                raise
            self.step("书房暂不可用，继续切换音乐" if target == "music" else "书房暂不可用，继续切换 H3", backup_error=message(exc),
                      warning="切换时书房未接管，公网推理可能暂时不可用。")
            return False
        self.step("书房接管验证通过", **{field: probe})
        return True

    def release(self, mode, info, target):
        service = self.workers[mode]
        inference = mode == "inference"
        kind = "音乐" if mode == "music" else "图像" if mode == "image" else "视频"
        restore = info["accepting"] is True
        if inference:
            self.step("验证书房 3060 真实推理")
            backup_ready = self.check_backup("backup_probe", target)
            self.step("正在暂停客厅接单")
        else:
            # Imagen submits one /prompt per image and fetches each result before
            # submitting the next. Do not close admission in the middle of a batch.
            if mode == "image" and info.get("in_flight") != 0:
                raise RuntimeError("Imagen 正在生成或取回图片，请等整批完成后再切换。")
            self.step(f"暂停{kind}提交")
        try:
            service.freeze()
            if inference and backup_ready:
                self.step("等待网关确认书房接管")
                backup_ready = self.check_backup("failover_probe", target)
            self.step("等待在途请求完成" if inference else f"等待{kind}任务完成")
            self.drain(service)
            if inference and backup_ready:
                self.step("复核书房接管")
                self.check_backup("final_probe", target)
                self.drain(service)
        except Exception:
            if restore:
                service.admit()
            raise
        # After stop starts, never reopen admission without a fresh load and verification.
        self.step("正常关闭原模型")
        service.stop()

    def switch(self, target, cfg):
        old, workers = self.inspect()
        if old == "unknown":
            raise RuntimeError("检测到冲突或未受管的进程。")
        ai = workers["inference"]
        if target == "inference":
            self.m.check_front()
            self.m.ai.preflight(cfg)
        elif target in ("image", "video", "music"):
            self.workers[target].preflight()
        self.step("核对显存及任务", before_mib=self.m.vram()[0])
        reuse = (old == target and old in workers and workers[old]["ready"]
                 and (old != "inference" or ai["settings"] == cfg))
        if not reuse:
            if old in workers:
                if old == "video" and hasattr(self.m, "music"):
                    with self.m.music.video_guard():
                        self.release(old, workers[old], target)
                else:
                    self.release(old, workers[old], target)
            self.step("确认模型已退出并释放显存")
            used = self.m.check_free()
            if self.inspect()[0] not in ("idle", "game"):
                raise RuntimeError("检测到其他进程启动，未继续加载。")
            self.step("显存已释放", released_mib=used)
        if target == "inference":
            if not reuse:
                self.step("加载 Basalt 图文模型")
                self.m.ai.start(cfg)
            self.step("验证本机真实推理")
            receipt = self.m.ai.probe()
            self.step("连接聊天入口和 FRP", inference_probe=receipt)
            self.m.front()
            self.m.ai.admit()
            try:
                route = self.m.verify_front(cfg)
            except Exception:
                if not (reuse and ai["accepting"]):
                    self.m.ai.freeze()
                raise
            self.step("推理入口已验证", route_probe=route)
        elif target in ("image", "video", "music"):
            self.step("加载 ACE Music V1 Flash" if target == "music" else "启动 Imagen 本地 H3 图像服务" if target == "image" else "启动 H3 视频服务")
            if not reuse:
                self.workers[target].start()
            elif not workers[target]["accepting"]:
                self.workers[target].admit()
        actual, workers = self.inspect()
        if target in workers:
            worker = workers[target]
            if actual != target or not worker["ready"] or not worker["accepting"]:
                raise RuntimeError("目标服务未通过最终就绪检查。")
        self.step("已就绪", after_mib=self.m.vram()[0])

    def run(self, tid):
        # Finish the batch in video mode. Only a new request may switch away.
        t = self.s["transitions"][tid]
        target = t["desired_mode"]
        try:
            self.switch(target, t["settings"])
            with self.lock:
                self.s["mode"] = target
                if target == "inference":
                    self.s["settings"] = t["settings"]
                t.update(state="succeeded", updated_at=now())
                if target != "video" or not self.jobs("queued"):
                    self.commit()
                    return
                self.claim_job()
        except Exception as e:
            with self.lock:
                err = message(e)
                t.update(state="failed", error=err, updated_at=now(), transition_step="切换未完成")
                self.s["last_error"] = err
                self.fail_waiting("任务未提交。" + err)
                self.commit()
            return
        while True:
            with self.lock:
                job = self.jobs("running")[0]
            try:
                receipt = self.m.h3.run_video(job["job_id"], job["workflow_ref"], job["inputs_ref"])
                if not receipt.get("artifact_ref") or not receipt.get("receipt"):
                    raise RuntimeError("未确认成品，暂停后续任务。")
            except Exception as e:
                with self.lock:
                    self.s["last_error"] = message(e)
                    job.update(state="failed", error=message(e), updated_at=now())
                    self.fail_waiting("前一任务失败，未提交此任务。请核实后重新排队。")
                    self.commit()
                return
            with self.lock:
                job.update(state="succeeded", artifact_ref=receipt["artifact_ref"],
                           receipt=receipt["receipt"], updated_at=now())
                if self.jobs("queued"):
                    self.claim_job()
                else:
                    self.commit()
                    return

    def claim_job(self):
        self.jobs("queued")[0].update(state="running", updated_at=now())
        self.commit()
