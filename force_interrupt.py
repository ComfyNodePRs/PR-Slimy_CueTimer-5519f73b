"""
Slimy_CueTimer: 強制中止 (Force Stop)
------------------------------------
ComfyUI 標準の中止は「中止フラグを立て、サンプラーのステップの区切りで確認して止まる」
方式のため、1ステップが長い処理・VAEデコード・モデルロード・フラグを見ないカスタムノード
の最中は止まらない。ここではプロセスを再起動せずに、それらの最中でも止める。

  1. まず通常の中止フラグを立てる(ステップの区切りに来れば普通に止まる)
  2. 猶予時間内に止まらなければ、実行スレッドに InterruptProcessingException を
     非同期例外として注入する(PyThreadState_SetAsyncExc)
     → Python のコードが次に実行された時点で例外が発生し、ComfyUI 標準の
       「中止」処理経路(execution_interrupted)で後始末される
  3. 強制中止のあとはモデルをアンロードして VRAM を解放する
     (モデルのロード/パッチ適用の途中で止めた場合に壊れた状態を残さないため)

API: POST /slimy/cuetimer/force_interrupt   body: {"grace": 秒(省略時 1.0)}
     → {"status": "idle" | "interrupted" | "forced" | "error"}
"""

import asyncio
import ctypes
import logging
import sys
import threading
import time

LOG = logging.getLogger("Slimy_CueTimer")

_state = {"running": False, "forced": False}
_lock = threading.Lock()
_installed = False
_wrapper_code = None


def install():
    global _installed, _wrapper_code
    if _installed:
        return
    _installed = True

    from aiohttp import web
    import comfy.model_management as mm
    import execution
    from server import PromptServer

    class SlimyForceInterrupt(mm.InterruptProcessingException):
        """注入する例外。標準の中止例外を継承し、標準の中止処理で回収されるようにする。"""

    # ------------------------------------------------------------------
    # PromptExecutor.execute をラップ
    #   - 実行中かどうかを正確に把握する(待機中のスレッドに例外を入れると、
    #     キュー処理スレッド自体が死ぬため、実行中以外は絶対に注入しない)
    #   - 標準処理から漏れた中止例外を回収する保険(asyncio 内部で発生した場合など)
    #   - 強制中止後の後始末
    # ------------------------------------------------------------------
    orig_execute = execution.PromptExecutor.execute

    def _slimy_safe_execute(self, *args, **kwargs):
        prompt_id = args[1] if len(args) > 1 else kwargs.get("prompt_id")
        _state["running"] = True
        try:
            return orig_execute(self, *args, **kwargs)
        except mm.InterruptProcessingException:
            LOG.warning("[Slimy_CueTimer] 漏れた中止例外を回収しました (prompt_id=%s)", prompt_id)
            self.success = False
            try:
                self.add_message(
                    "execution_interrupted",
                    {"prompt_id": prompt_id, "node_id": None, "node_type": None, "executed": []},
                    broadcast=True,
                )
            except Exception:
                pass
        finally:
            _state["running"] = False
            if _state["forced"]:
                _state["forced"] = False
                _cleanup_after_force(mm)

    execution.PromptExecutor.execute = _slimy_safe_execute
    _wrapper_code = _slimy_safe_execute.__code__

    def _running_prompt_ids():
        try:
            q = PromptServer.instance.prompt_queue
            with q.mutex:
                return {item[1] for item in q.currently_running.values()}
        except Exception:
            return set()

    def _inject(tid):
        n = ctypes.pythonapi.PyThreadState_SetAsyncExc(
            ctypes.c_ulong(tid), ctypes.py_object(SlimyForceInterrupt)
        )
        if n > 1:
            # 想定外: 複数スレッドに入った → 取り消す
            ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(tid), None)
            raise RuntimeError("複数のスレッドに例外が入ったため取り消しました")
        return n == 1

    @PromptServer.instance.routes.post("/slimy/cuetimer/force_interrupt")
    async def slimy_cuetimer_force_interrupt(request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        try:
            grace = max(0.0, float(body.get("grace", 1.0)))
        except Exception:
            grace = 1.0

        running = _running_prompt_ids()
        if not running or not _state["running"]:
            return web.json_response({"status": "idle"})

        # 1) まず通常の中止
        mm.interrupt_current_processing(True)

        # 2) 猶予時間内に止まればそれでよし
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            await asyncio.sleep(0.1)
            if not (running & _running_prompt_ids()) or not _state["running"]:
                return web.json_response({"status": "interrupted"})

        # 3) 止まらなければ例外を注入
        with _lock:
            tid = _find_executing_thread()
            if tid is None or not _state["running"]:
                return web.json_response({"status": "interrupted"})
            _state["forced"] = True
            try:
                ok = _inject(tid)
            except Exception as e:
                _state["forced"] = False
                return web.json_response({"status": "error", "message": str(e)}, status=500)

        LOG.warning("[Slimy_CueTimer] 強制中止: 実行スレッド %s に中止例外を注入しました", tid)
        return web.json_response({"status": "forced" if ok else "error"})


def _find_executing_thread():
    """ラッパーがスタック上にある(=ワークフロー実行中の)スレッドIDを返す。"""
    for tid, frame in sys._current_frames().items():
        f = frame
        while f is not None:
            if f.f_code is _wrapper_code:
                return tid
            f = f.f_back
    return None


def _cleanup_after_force(mm):
    try:
        mm.interrupt_current_processing(False)
        mm.unload_all_models()
        mm.soft_empty_cache()
        LOG.info("[Slimy_CueTimer] 強制中止後: モデルをアンロードして VRAM を解放しました")
    except Exception:
        LOG.exception("[Slimy_CueTimer] 強制中止後の後始末でエラー")
