"""Final transcript in a separate process: python -m bench.worker <session folder>.

Reads job.json, writes progress.json while working and transcript.json (or error.json) at the
end, then exits, so the video memory is free again for Ollama.

Out of memory (video memory or RAM) → the Ollama models are dropped and the same step runs again, then the
batched pipeline gives way to one-by-one (`Freer`, `retry_on_memory`, `transcribe_safely`). Meeting 10 on
07.12.2026: the site assistant loaded a model while the transcription ran — «CUDA failed with error out of
memory», then «Unable to allocate 87.8 MiB» (RAM); the third try went through only after Ollama was unloaded.
"""
import gc
import sys
import time
import traceback
from pathlib import Path

import numpy as np

from . import cuda, gpu
from .engines import HALLUCINATIONS
from .store import read_json, write_json

SR = 16000
SILENT_PEAK = 0.003
MAX_FREES = 3            # Ollama unloads per run: a model loaded again and again must not loop forever


class Progress:
    def __init__(self, folder):
        self.path = folder / "progress.json"
        self.last = 0.0
        self.state = {"stage": "start", "text": "Готуюсь…", "done_s": 0, "total_s": 0}

    def set(self, stage, text, force=True, **extra):
        self.state.update(stage=stage, text=text, **extra)
        now = time.time()
        if force or now - self.last > 1.5:
            self.last = now
            self.state["updated"] = round(now, 1)
            try:
                write_json(self.path, self.state)
            except OSError:  # progress is only for the page: a busy file must never stop the transcription
                pass


def friendly(exc):
    msg = str(exc)
    low = msg.lower()
    if "out of memory" in low:
        return ("Не вистачило пам'яті відеокарти — навіть після вивантаження моделей Ollama. "
                "Спробуйте «процесор» або пізніше.")
    if isinstance(exc, MemoryError) or "unable to allocate" in low:
        return ("Не вистачило оперативної пам'яті RAG-ПК — навіть після вивантаження моделей Ollama. "
                "Закрийте зайве на RAG-ПК і спробуйте ще раз.")
    if "cublas" in low or ("cuda" in low and "dll" in low):
        return "Не знайдено бібліотеку CUDA (cuBLAS 12) — перевірте встановлення пакета nvidia-cublas-cu12."
    if "local_files_only" in low or "cannot find the requested files" in low:
        return "Модель Whisper ще не завантажена на RAG-ПК (setup.ps1 завантажує її в D:\\Meeting\\models)."
    if "invalid data" in low or "could not find" in low or "error opening" in low:
        return "Не вдалося прочитати аудіо з цього файлу."
    return msg[:300] or exc.__class__.__name__


def is_memory_error(exc):
    """Out of video memory (CTranslate2: «CUDA failed with error out of memory») or of RAM (numpy MemoryError:
    «Unable to allocate 87.8 MiB for an array …»)."""
    if isinstance(exc, MemoryError):
        return True
    low = str(exc).lower()
    return isinstance(exc, RuntimeError) and ("out of memory" in low or "unable to allocate" in low)


class Freer:
    """Drops the Ollama models when memory runs out: the site assistant may load one while the transcription
    runs, and Ollama then takes the video memory or, with the card full, RAM. `steps` — what was done, for
    the metrics and the page."""

    def __init__(self, job, unload=None):
        self.url = (job.get("ollama_url") or "") if job.get("allow_unload", True) else ""
        self.unload = unload or gpu.ollama_unload
        self.count = 0
        self.unloaded = list(job.get("unloaded") or [])
        self.steps = []

    def free(self):
        """True when some model was dropped — worth repeating the step that ran out of memory."""
        if not self.url or self.count >= MAX_FREES:
            return False
        self.count += 1
        try:
            names = list(self.unload(self.url) or [])
        except Exception:  # noqa: BLE001 - Ollama down: nothing to free
            names = []
        gc.collect()
        self.unloaded += [n for n in names if n not in self.unloaded]
        if names:
            self.steps.append("вивантажено Ollama: " + ", ".join(names))
        return bool(names)


def retry_on_memory(fn, freer, progress=None, stage="load"):
    """fn() again after dropping the Ollama models, while that frees something; other errors go up at once."""
    while True:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - only memory errors are retried
            if not is_memory_error(exc) or not freer.free():
                raise
            if progress is not None:
                progress.set(stage, "Не вистачило пам'яті — вивантажив моделі Ollama, пробую ще раз…")


def transcribe_safely(model, pipe, batch, audio, language, job, on_segment, freer, progress):
    """One track; out of memory → drop the Ollama models and repeat, then one by one instead of in batches.

    Returns (segments, language info, pipe, batch) — the pipe and batch that worked go on to the next track.
    """
    while True:
        try:
            found, lang = transcribe_track(model, pipe, audio, language, {**job, "batch_size": batch}, on_segment)
            return found, lang, pipe, batch
        except Exception as exc:  # noqa: BLE001 - only memory errors are retried
            if not is_memory_error(exc):
                raise
            if freer.free():
                progress.set("transcribe", "Не вистачило пам'яті — вивантажив моделі Ollama, розшифровую ще раз…")
                continue
            if pipe is None:
                raise
            pipe, batch = None, 1
            freer.steps.append("без пакетів (batch 1)")
            progress.set("transcribe", "Не вистачило пам'яті — розшифровую повільніше, без пакетів…")


def decode(path, stereo):
    """Any audio/video file -> float32 16 kHz (mono, or (left, right)).

    Same steps as faster_whisper.decode_audio, without its av.open(metadata_errors=...) that
    PyAV 19 no longer accepts.
    """
    import av

    raw = bytearray()
    with av.open(str(path), mode="r") as container:
        stream = next((s for s in container.streams if s.type == "audio"), None)
        if stream is None:
            raise ValueError("invalid data: no audio stream")
        resampler = av.AudioResampler(format="s16", layout="stereo" if stereo else "mono", rate=SR)
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                raw += out.to_ndarray().tobytes()
        for out in resampler.resample(None):
            raw += out.to_ndarray().tobytes()
    audio = np.frombuffer(bytes(raw), dtype=np.int16).astype(np.float32) / 32768.0
    if stereo:
        return audio[0::2], audio[1::2]
    return audio


def load_tracks(job):
    if job["split"]:
        left, right = decode(job["audio"], stereo=True)
        tracks = {"L": left, "R": right}
    else:
        tracks = {"M": decode(job["audio"], stereo=False)}
    return {ch: audio for ch, audio in tracks.items() if ch in job["channels"]}


def transcribe_track(model, pipe, audio, language, job, on_segment):
    # without_timestamps=False: the batched pipeline defaults to True, which gives ~30-60 s lines
    kwargs = dict(language=language or None, beam_size=int(job["beam_size"]), vad_filter=True,
                  condition_on_previous_text=False, multilingual=not language, without_timestamps=False,
                  hotwords=job.get("hotwords") or None)
    if pipe is not None:
        segments, info = pipe.transcribe(audio, batch_size=int(job["batch_size"]), **kwargs)
    else:
        segments, info = model.transcribe(audio, **kwargs)
    out = []
    for seg in segments:
        text = seg.text.strip()
        on_segment(seg.end)
        if not text or text.lower() in HALLUCINATIONS:
            continue
        out.append({"start": round(seg.start, 2), "end": round(seg.end, 2), "text": text,
                    "avg_logprob": round(seg.avg_logprob, 3), "no_speech_prob": round(seg.no_speech_prob, 3)})
    return out, {"language": info.language, "probability": round(info.language_probability or 0, 3)}


def run(folder):
    job = read_json(folder / "job.json")
    progress = Progress(folder)
    started = time.time()
    freer = Freer(job)
    progress.set("decode", "Читаю аудіо…")
    tracks = retry_on_memory(lambda: load_tracks(job), freer, progress, "decode")
    audio_s = max((len(a) for a in tracks.values()), default=0) / SR
    active = {ch: a for ch, a in tracks.items() if a.size and float(np.abs(a).max()) > SILENT_PEAK}
    skipped = sorted(set(tracks) - set(active))
    decode_s = time.time() - started
    total = sum(len(a) for a in active.values()) / SR

    cuda.setup()
    from faster_whisper import BatchedInferencePipeline, WhisperModel

    sampler = gpu.Sampler() if job["device"] == "cuda" else None
    if sampler:
        sampler.start()
    progress.set("load", f"Завантажую модель {job['model']}…", total_s=round(total, 1))
    t0 = time.time()
    model = retry_on_memory(
        lambda: WhisperModel(job["model"], device=job["device"], compute_type=job["compute_type"],
                             cpu_threads=int(job["cpu_threads"]), download_root=job["whisper_dir"],
                             local_files_only=True),
        freer, progress, "load")
    load_s = time.time() - t0
    batch = int(job["batch_size"]) if job["device"] == "cuda" else 1
    pipe = BatchedInferencePipeline(model) if batch > 1 else None

    segments, languages, done = [], {}, 0.0
    t1 = time.time()
    for ch, audio in active.items():
        offset = done

        def on_segment(end, offset=offset):
            progress.set("transcribe", "Розшифровую…", force=False, done_s=round(offset + end, 1), total_s=round(total, 1))

        found, lang, pipe, batch = transcribe_safely(model, pipe, batch, audio, job["channels"].get(ch), job,
                                                      on_segment, freer, progress)
        for seg in found:
            seg["ch"] = ch
        segments.extend(found)
        languages[ch] = lang
        done += len(audio) / SR
    transcribe_s = time.time() - t1
    if sampler:
        sampler.stop()
    compute = getattr(model.model, "compute_type", job["compute_type"])
    segments.sort(key=lambda s: (s["start"], s["ch"]))
    metrics = {
        "model": job["model"], "device": job["device"], "compute_type": compute,
        "beam_size": int(job["beam_size"]), "batch_size": batch,
        "audio_s": round(audio_s, 1), "channels_s": round(total, 1), "skipped_silent": skipped,
        "decode_s": round(decode_s, 1), "load_s": round(load_s, 1), "transcribe_s": round(transcribe_s, 1),
        "total_s": round(time.time() - started, 1),
        "speed_x": round(total / transcribe_s, 2) if transcribe_s > 0 else None,
        "vram_before_mb": sampler.start_used if sampler else None,
        "vram_peak_mb": sampler.peak if sampler else None,
        "ollama_unloaded": freer.unloaded,
        "memory_steps": freer.steps,
        "fallback": job.get("fallback"),
    }
    return {"model": job["model"], "languages": languages, "segments": segments, "metrics": metrics,
            "created": time.strftime("%Y-%m-%d %H:%M:%S")}


def main():
    folder = Path(sys.argv[1])
    (folder / "error.json").unlink(missing_ok=True)
    try:
        result = run(folder)
        write_json(folder / "transcript.json", result)
    except Exception as exc:  # noqa: BLE001 - the page shows a readable error
        traceback.print_exc()
        try:
            write_json(folder / "error.json", {"message": friendly(exc), "detail": repr(exc)[:500],
                                              "at": time.strftime("%Y-%m-%d %H:%M:%S")})
        except OSError:
            pass  # the exit code alone still tells the server that it failed
        sys.exit(1)
    try:
        write_json(folder / "progress.json", {"stage": "done", "text": "Готово", "updated": round(time.time(), 1)})
    except OSError:
        pass  # transcript.json is written; the exit code 0 is what counts


if __name__ == "__main__":
    main()
