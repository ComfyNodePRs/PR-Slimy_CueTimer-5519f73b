"""
KSampler標準プレビューは1枚のまま維持し、CueTimerだけへ複数コマのストリップを送る。
プレビュー窓はKSamplerのステップ進捗に応じて動画時間軸上を後方へスライドする。

例（100フレーム / 20ステップ）:
  step 1  -> 0-7
  step 10 -> 50-57
  step 20 -> 92-99

KSampler側には、その窓の最後の1コマだけを返す。

MiniMax H3 + Tiny VAE (taeh3):
  ComfyUIのプレビュー方式が TAESD で、models/vae_approx に taeh3 がある場合、
  本体が読み込んだ Tiny VAE を借りてストリップを実画像でデコードする(高画質)。
  専用のデコーダは持たない。それ以外(他モデル / Tiny VAEなし / 失敗時)は
  これまでどおり latent2rgb のストリップになる。
"""

import base64
import io
from contextvars import ContextVar

import numpy as np
import torch
from PIL import Image

# CueTimerのループアニメーションに含める最大コマ数。
# 8へ戻す場合は、この値だけを8に変更する。
MAX_PREVIEW_FRAMES = 16

# ---- MiniMax H3 の Tiny VAE ストリップ -------------------------------------
# H3 の latent は 5コマで動画17フレーム分のまとまり。窓はまとまり単位で取る。
H3_LATENT_GROUP = 5
# 1回にデコードするまとまりの数。3 = latent 15コマ = 約39フレーム(約1.6秒)。
# サンプリングが遅くなる / VRAMが苦しい場合は 2 や 1 に減らす。
TAE_PREVIEW_GROUPS = 3
# ストリップ1コマの長辺(px)。大きいほど綺麗だが転送が重くなる。
TAE_FRAME_MAX_SIDE = 384
# ストリップのJPEG品質。
TAE_JPEG_QUALITY = 85
# 何ステップに1回 Tiny VAE でデコードするか(1 = 毎ステップ)。間のステップは
# CueTimerの表示を更新しない(前のストリップが出たまま)。
TAE_EVERY_N_STEPS = 1
_PREVIEW_PROGRESS = ContextVar("slimy_preview_progress", default=None)


def _tensor_to_pil(t: torch.Tensor) -> Image.Image:
    t = t.detach().float().cpu()
    if t.min() < -0.01:
        t = (t + 1.0) / 2.0
    t = torch.clamp(t, 0.0, 1.0)
    arr = (t.numpy() * 255).astype(np.uint8)
    arr = np.moveaxis(arr, 0, 2)
    return Image.fromarray(arr)


def _image_to_data_url(image: Image.Image, jpeg_quality: int = 0) -> str:
    """PNG のデータURL。jpeg_quality > 0 なら JPEG(実画像ストリップ用: 大きいので)。"""
    buf = io.BytesIO()
    if jpeg_quality > 0:
        image.save(buf, format="JPEG", quality=int(jpeg_quality))
        mime = "image/jpeg"
    else:
        image.save(buf, format="PNG", optimize=False)
        mime = "image/png"
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _hwc_to_pil(frame_hwc: torch.Tensor) -> Image.Image:
    """[H, W, 3] 0..1 -> PIL RGB"""
    arr = frame_hwc.detach().float().clamp(0.0, 1.0).mul(255.0).round().to(torch.uint8).cpu().numpy()
    return Image.fromarray(arr)


class _SlidingWindowPreviewer:
    def __init__(self, base_previewer, device, latent_format):
        self.base = base_previewer
        self.device = device
        self.latent_format = latent_format
        self._taesd = None

    def _get_taesd(self):
        # CueTimer専用にTAESDをGPUへ追加常駐させない。
        # 標準previewerとは別のデコーダを保持すると、実行後も専用GPUメモリが
        # 解放されにくくなるため、ストリップは軽量latent2rgbで生成する。
        return None

    def _latent2rgb_frame(self, latent_chw):
        factors = getattr(self.latent_format, "latent_rgb_factors", None)
        if factors is None:
            rgb = latent_chw.mean(dim=0, keepdim=True).repeat(3, 1, 1)
            return _tensor_to_pil(rgb)
        factors_t = torch.tensor(
            factors,
            device=latent_chw.device,
            dtype=latent_chw.dtype,
        )
        rgb = torch.einsum("chw,cr->rhw", latent_chw, factors_t)
        # 本体の Latent2RGBPreviewer と同じ補正値(bias)を足して色を揃える。
        # bias がある場合は本体と同じく -1..1 として 0..1 へ変換する。
        bias = getattr(self.latent_format, "latent_rgb_factors_bias", None)
        if bias is not None:
            bias_t = torch.tensor(bias, device=rgb.device, dtype=rgb.dtype).view(3, 1, 1)
            rgb = ((rgb + bias_t + 1.0) / 2.0).clamp(0.0, 1.0)
            arr = (rgb.detach().float().cpu().numpy() * 255).astype(np.uint8)
            return Image.fromarray(np.moveaxis(arr, 0, 2))
        return _tensor_to_pil(rgb)

    # ---- MiniMax H3: 本体の Tiny VAE を借りた実画像ストリップ ----------------

    def _h3_tiny_vae(self):
        """本体のプレビュー用 Tiny VAE(H3用)。無ければ None。
        プレビュー方式が TAESD で taeh3 があるとき、base は TAEHVPreviewerImpl で
        .taesd に comfy.sd.VAE を持つ。"""
        if getattr(self, "_tae_disabled", False):
            return None
        vae = getattr(self.base, "taesd", None)
        fsm = getattr(vae, "first_stage_model", None)
        if vae is None or not getattr(fsm, "is_h3", False) or not hasattr(vae, "decode"):
            return None
        return vae

    def _decode_tae_frames(self, vae, x0):
        """-> (frames [N, H, W, 3] 0..1 CPU, 窓の先頭latentコマ) / 失敗時は例外。"""
        total = int(x0.shape[2])
        groups_total = max(1, -(-total // H3_LATENT_GROUP))
        groups = max(1, min(int(TAE_PREVIEW_GROUPS), groups_total))
        start_group = self._window_start(groups_total, groups)
        a = start_group * H3_LATENT_GROUP
        b = min(total, a + groups * H3_LATENT_GROUP)
        samples = x0[:1, :, a:b]

        # 本体の TAEHVPreviewerImpl と同じ手順(compile_preview のメモリ計画に参加する)
        graph = False
        try:
            import comfy.model_prefetch as _mp
            dev = getattr(vae, "device", None)
            if getattr(self.base, "compile_preview", False) and dev is not None and _mp.malloc_graph_enabled(dev):
                _mp.malloc_graph_begin(dev)
                graph = True
        except Exception:
            _mp = None
        try:
            with torch.no_grad():
                frames = vae.decode(samples)[0]  # [T, H, W, 3] 0..1
        finally:
            if graph:
                try:
                    _mp.malloc_graph_end()
                except Exception:
                    pass
        if frames.ndim != 4 or int(frames.shape[0]) < 1:
            raise RuntimeError(f"unexpected Tiny VAE output shape {tuple(frames.shape)}")
        n = int(frames.shape[0])
        want = min(MAX_PREVIEW_FRAMES, n)
        idx = sorted({int(round(i * (n - 1) / max(1, want - 1))) for i in range(want)})
        return frames[idx].detach().float().cpu(), a

    @staticmethod
    def _frames_to_strip(frames_nhwc):
        """[N, H, W, 3] -> 横並びストリップ(1コマは長辺 TAE_FRAME_MAX_SIDE まで縮小)"""
        n, h, w = int(frames_nhwc.shape[0]), int(frames_nhwc.shape[1]), int(frames_nhwc.shape[2])
        scale = min(1.0, float(TAE_FRAME_MAX_SIDE) / float(max(h, w)))
        x = frames_nhwc.permute(0, 3, 1, 2)
        if scale < 1.0:
            nh, nw = max(1, round(h * scale)), max(1, round(w * scale))
            x = torch.nn.functional.interpolate(x, size=(nh, nw), mode="area")
        strip = torch.cat(list(x.permute(0, 2, 3, 1)), dim=1)  # [H, N*W, 3]
        return _hwc_to_pil(strip)

    def _tae_preview(self, preview_format, x0):
        """Tiny VAE のストリップを CueTimer へ送り、KSampler用の戻り値を返す。
        Tiny VAE が使えない / このステップは間引く場合は None。"""
        vae = self._h3_tiny_vae()
        if vae is None:
            return None
        every = max(1, int(TAE_EVERY_N_STEPS))
        progress = _PREVIEW_PROGRESS.get()
        if every > 1 and progress:
            try:
                step, total_steps = int(progress[0]), int(progress[1])
                if (step + 1) % every != 0 and (step + 1) < total_steps:
                    # 間引くステップ: CueTimerは更新せず、KSamplerには本体の1コマを返す
                    return self.base.decode_latent_to_preview_image(preview_format, x0)
            except (TypeError, ValueError):
                pass
        try:
            frames, start = self._decode_tae_frames(vae, x0)
        except Exception as e:
            # 毎ステップ失敗し続けないよう、このサンプリングでは以後 latent2rgb に戻す
            self._tae_disabled = True
            print(f"[Slimy_CueTimer] Tiny VAE プレビュー失敗、latent2rgb に戻します: {type(e).__name__}: {e}")
            return None
        strip = self._frames_to_strip(frames)
        self._send_cuetimer_preview(strip, int(frames.shape[0]), start, jpeg_quality=TAE_JPEG_QUALITY)
        # KSampler本体には窓の最後の1コマ(デコード済み)を返す: 二度デコードしない
        try:
            import latent_preview
            max_res = latent_preview.MAX_PREVIEW_RESOLUTION
        except Exception:
            max_res = 512
        return ("JPEG", _hwc_to_pil(frames[-1]), max_res)

    @staticmethod
    def _window_start(total_frames: int, window_size: int) -> int:
        max_start = max(0, total_frames - window_size)
        progress = _PREVIEW_PROGRESS.get()
        if not progress:
            return 0

        step, total_steps = progress
        try:
            step = int(step)
            total_steps = int(total_steps)
        except (TypeError, ValueError):
            return 0

        if step <= 0 or total_steps <= 1:
            return 0

        # callbackのstepは0始まり。表示上のstep番号は step+1。
        # 100f/20stepsなら step10で start=50、最終stepで92へクランプ。
        ratio = min(1.0, max(0.0, (step + 1) / total_steps))
        return min(max_start, round(total_frames * ratio))

    def _decode_strip(self, x0, start: int, count: int) -> Image.Image:
        frames = []
        # CueTimer用ストリップは追加モデルを使わずlatent2rgbだけで作る。
        # これにより独自TAESDのGPU常駐と、各ステップ16回のデコードを避ける。
        with torch.no_grad():
            for t in range(start, start + count):
                frames.append(self._latent2rgb_frame(x0[0, :, t]))

        width, height = frames[0].size
        strip = Image.new("RGB", (width * len(frames), height))
        for i, frame in enumerate(frames):
            strip.paste(frame, (i * width, 0))
        return strip

    @staticmethod
    def _send_cuetimer_preview(strip: Image.Image, frame_count: int, start: int, jpeg_quality: int = 0):
        try:
            from server import PromptServer

            PromptServer.instance.send_sync(
                "slimy_peep_preview",
                {
                    "image": _image_to_data_url(strip, jpeg_quality),
                    "frames": frame_count,
                    "start": start,
                },
            )
        except Exception as e:
            print(f"[Slimy_CueTimer] CueTimer専用プレビュー送信失敗: {e}")

    def decode_latent_to_preview_image(self, preview_format, x0):
        if getattr(x0, "ndim", 0) != 5 or x0.shape[2] <= 1:
            return self.base.decode_latent_to_preview_image(preview_format, x0)

        # MiniMax H3 + Tiny VAE: 実画像のストリップ(使えなければ下の latent2rgb へ)
        try:
            out = self._tae_preview(preview_format, x0)
            if out is not None:
                return out
        except Exception as e:
            self._tae_disabled = True
            print(f"[Slimy_CueTimer] Tiny VAE プレビュー失敗、latent2rgb に戻します: {type(e).__name__}: {e}")

        try:
            total_frames = int(x0.shape[2])
            frame_count = min(MAX_PREVIEW_FRAMES, total_frames)
            start = self._window_start(total_frames, frame_count)

            # CueTimerには設定したコマ数のプレビュー窓を送る。
            strip = self._decode_strip(x0, start, frame_count)
            self._send_cuetimer_preview(strip, frame_count, start)

            # KSampler本体には窓の最後の1コマだけを返す。
            last_index = start + frame_count - 1
            selected = x0[:, :, last_index:last_index + 1]
            return self.base.decode_latent_to_preview_image(preview_format, selected)
        except Exception as e:
            print(f"[Slimy_CueTimer] スライド窓プレビュー失敗、標準表示へフォールバック: {e}")
            return self.base.decode_latent_to_preview_image(preview_format, x0)

    def __getattr__(self, name):
        if name == "base":  # 初期化前の参照で無限再帰しないように
            raise AttributeError(name)
        return getattr(self.base, name)


def install():
    try:
        import latent_preview
    except ImportError:
        print("[Slimy_CueTimer] latent_previewが見つからず、preview patchをスキップしました")
        return

    if getattr(latent_preview, "_slimy_sliding_window_preview_patched", False):
        return

    original_get_previewer = latent_preview.get_previewer
    original_prepare_callback = latent_preview.prepare_callback

    def patched_get_previewer(device, latent_format):
        try:
            base = original_get_previewer(device, latent_format)
        except Exception as e:
            # 本体のプレビュー準備が失敗しても生成は止めない。
            # 例: プレビュー方式 TAESD で、models/vae_approx の Tiny VAE を本体が
            # 読み込めない場合(本体が未対応の形式のファイル)。latent2rgb で続行する。
            base = None
            if not getattr(latent_preview, "_slimy_previewer_error_logged", False):
                latent_preview._slimy_previewer_error_logged = True
                print(f"[Slimy_CueTimer] 本体のプレビュー準備に失敗したため latent2rgb で続行します: "
                      f"{type(e).__name__}: {e}")
            try:
                factors = getattr(latent_format, "latent_rgb_factors", None)
                if factors is not None:
                    base = latent_preview.Latent2RGBPreviewer(
                        factors,
                        getattr(latent_format, "latent_rgb_factors_bias", None),
                        getattr(latent_format, "latent_rgb_factors_reshape", None),
                    )
            except Exception:
                base = None
        if base is None:
            return None
        return _SlidingWindowPreviewer(base, device, latent_format)

    def patched_prepare_callback(model, steps, x0_output_dict=None):
        original_callback = original_prepare_callback(model, steps, x0_output_dict)

        def callback(step, x0, x, total_steps):
            token = _PREVIEW_PROGRESS.set((step, total_steps))
            try:
                return original_callback(step, x0, x, total_steps)
            finally:
                _PREVIEW_PROGRESS.reset(token)

        return callback

    latent_preview.get_previewer = patched_get_previewer
    latent_preview.prepare_callback = patched_prepare_callback
    latent_preview._slimy_sliding_window_preview_patched = True
    print(f"[Slimy_CueTimer] KSampler 1コマ / CueTimer 最大{MAX_PREVIEW_FRAMES}コマ・スライド窓patchを適用しました")
