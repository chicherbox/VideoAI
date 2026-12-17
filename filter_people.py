r"""VideoAI: sequential CUDA person detection + persistent presence segments.

Windows / PowerShell:
  .\.venv\Scripts\python.exe .\filter_people.py
Requires: CUDA PyTorch, ultralytics, opencv-python, numpy, FFmpeg/FFprobe.
CUDA workers can be added at runtime; frame decisions remain strictly ordered.
Only one file runs at a time; Tk owns the UI thread.
Detector preserves native pixels. Record from appearance to last detection.
Gaps up to 60 seconds of SOURCE time are included only when a person returns.
Unconfirmed trailing gaps are excluded at timeout, stop and EOF. No LM Studio.
Each source has an adjacent .log with resumable frame decisions. MP4/audio
assembly starts only after full analysis; the .log is deleted after publication.
"""
from __future__ import annotations

import os
for _variable in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ[_variable] = "1"

import base64
import csv
from contextlib import contextmanager
import hashlib
import json
import math
from pathlib import Path
import queue
import re
import random
import sqlite3
import shutil
import subprocess
import threading
import time
import traceback
import types
import wave
import struct
from collections import deque
from dataclasses import dataclass, field, asdict

# Diagnostics starts BEFORE native libraries (OpenCV/NumPy/CUDA) are imported.
import sys
import logging
import logging.handlers
import faulthandler
import platform
import importlib.metadata
import atexit
import tempfile
from datetime import datetime
import videoai_diagnostics as DIAG

LOG = logging.getLogger("VideoAI")
LOG.addHandler(logging.NullHandler())
DIAGNOSTIC_STATE = {}
DIAGNOSTIC_STOP = threading.Event()
SESSION_SUCCESS = threading.Event()
DIAGNOSTIC_ERRORS = threading.Event()
_DIAGNOSTIC_THREAD = None
_STDERR_DUP = None
LOG_DIRECTORY = None
_CRASH_HANDLE = None
_NATIVE_HANDLE = None
_DIAGNOSTIC_MANAGER = None


class DiagnosticStream:
    def __init__(self, original, level):
        self.original,self.level=original,level
    def write(self, text):
        if text:
            if self.original is not None:
                try:self.original.write(text);self.original.flush()
                except (OSError,ValueError):pass
            stripped=text.strip()
            if stripped:LOG.log(self.level,"CONSOLE %s",stripped)
        return len(text)
    def flush(self):
        if self.original is not None:
            try:self.original.flush()
            except (OSError,ValueError):pass
    def __getattr__(self,name):return getattr(self.original,name)


def diagnostic_stage(stage, **values):
    DIAGNOSTIC_STATE[threading.current_thread().name]={"stage":stage,"time":time.time(),**values}
    DIAG.frame_event("STAGE",stage=stage,**values)


def resource_snapshot():
    result={"threads":len(threading.enumerate())}
    try:
        import psutil
        process=psutil.Process()
        memory=process.memory_info();system=psutil.virtual_memory()
        result.update(rss_mb=round(memory.rss/1024**2),available_mb=round(system.available/1024**2),ram_percent=system.percent)
        if hasattr(memory,"private"):result["private_mb"]=round(memory.private/1024**2)
    except Exception:
        if os.name=="nt":
            try:
                import ctypes
                class MemoryStatus(ctypes.Structure):
                    _fields_=[("length",ctypes.c_ulong),("load",ctypes.c_ulong)]+[(k,ctypes.c_ulonglong) for k in ("total_phys","avail_phys","total_page","avail_page","total_virtual","avail_virtual","extended")]
                status=MemoryStatus();status.length=ctypes.sizeof(status)
                if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                    result.update(available_mb=round(status.avail_phys/1024**2),ram_percent=status.load,commit_available_mb=round(status.avail_page/1024**2))
            except Exception:LOG.exception("Cannot read Windows memory counters")
    return result


def diagnostic_monitor():
    while not DIAGNOSTIC_STOP.wait(15):
        try:
            LOG.info("HEARTBEAT resources=%s workers=%s diagnostics=%s",resource_snapshot(),dict(DIAGNOSTIC_STATE),_DIAGNOSTIC_MANAGER.stats() if _DIAGNOSTIC_MANAGER else {})
            torch=sys.modules.get("torch")
            if torch is not None and torch.cuda.is_initialized():
                LOG.info("CUDA_MEMORY allocated=%s reserved=%s peak=%s",torch.cuda.memory_allocated(),torch.cuda.memory_reserved(),torch.cuda.max_memory_allocated())
            smi=shutil.which("nvidia-smi")
            if smi:
                result=DIAG.run_process([smi,"--query-gpu=name,driver_version,memory.total,memory.used,utilization.gpu,temperature.gpu","--format=csv,noheader,nounits"],capture_output=True,text=True,timeout=5,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
                LOG.info("NVIDIA rc=%s %s",result.returncode,(result.stdout or result.stderr).strip())
                owners=DIAG.run_process([smi,"--query-compute-apps=pid,process_name,used_gpu_memory","--format=csv,noheader,nounits"],capture_output=True,text=True,timeout=5,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
                LOG.info("NVIDIA_PROCESSES rc=%s %s",owners.returncode,(owners.stdout or owners.stderr).strip())
        except Exception:LOG.exception("Diagnostic monitor failed")


def setup_diagnostics():
    global LOG_DIRECTORY,_CRASH_HANDLE,_NATIVE_HANDLE,_DIAGNOSTIC_THREAD,_STDERR_DUP,_DIAGNOSTIC_MANAGER
    stamp=datetime.now().strftime("%Y%m%d_%H%M%S")+"_"+str(os.getpid())
    roots=[Path(r"D:\VideoAI")/"logs",Path(__file__).resolve().parent/"logs",Path(tempfile.gettempdir())/"VideoAI_logs"] if os.name=="nt" else [Path(__file__).resolve().parent/"logs"]
    for root in roots:
        try:
            LOG_DIRECTORY=root/stamp;LOG_DIRECTORY.mkdir(parents=True,exist_ok=False)
            _DIAGNOSTIC_MANAGER=DIAG.start(LOG_DIRECTORY)
            handler=_DIAGNOSTIC_MANAGER.handler
            break
        except OSError:LOG_DIRECTORY=None
    if LOG_DIRECTORY is None:raise RuntimeError("Не удалось создать каталог диагностического лога")
    class RememberErrors(logging.Filter):
        def filter(self,record):
            if record.levelno>=logging.ERROR:DIAGNOSTIC_ERRORS.set()
            return True
    handler.addFilter(RememberErrors())
    logging.raiseExceptions=False
    LOG.handlers.clear();LOG.addHandler(handler);LOG.setLevel(logging.DEBUG);LOG.propagate=False
    handler.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d %(levelname)-8s [%(threadName)s:%(thread)d] %(message)s",datefmt="%Y-%m-%d %H:%M:%S"))
    _CRASH_HANDLE=(LOG_DIRECTORY/"crash.txt").open("a",encoding="utf-8",buffering=1)
    try:
        faulthandler.enable(file=_CRASH_HANDLE,all_threads=True)
        # Periodic stacks also help when native code hangs instead of crashing.
        faulthandler.dump_traceback_later(120,repeat=True,file=_CRASH_HANDLE)
    except (OSError,RuntimeError):LOG.exception("faulthandler unavailable")
    if os.name=="nt":
        try:
            _NATIVE_HANDLE=(LOG_DIRECTORY/"native_stderr.txt").open("ab",buffering=0)
            _STDERR_DUP=os.dup(2)
            os.dup2(_NATIVE_HANDLE.fileno(),2)
        except (OSError,ValueError):LOG.exception("Native stderr redirection unavailable")
    sys.stdout=DiagnosticStream(sys.stdout,logging.INFO)
    sys.stderr=DiagnosticStream(sys.stderr,logging.ERROR)
    old_hook=sys.excepthook
    def exception_hook(kind,error,tb):
        LOG.critical("UNHANDLED MAIN EXCEPTION",exc_info=(kind,error,tb))
        old_hook(kind,error,tb)
    sys.excepthook=exception_hook
    def thread_hook(args):
        LOG.critical("UNHANDLED THREAD %s",args.thread.name if args.thread else "?",exc_info=(args.exc_type,args.exc_value,args.exc_traceback))
    threading.excepthook=thread_hook
    def shutdown():
        DIAGNOSTIC_STOP.set()
        try:faulthandler.cancel_dump_traceback_later()
        except RuntimeError:pass
        if _DIAGNOSTIC_THREAD is not None:_DIAGNOSTIC_THREAD.join(timeout=6)
        LOG.info("NORMAL PYTHON EXIT state=%s",dict(DIAGNOSTIC_STATE))
        DIAG.event("SESSION_END",success=SESSION_SUCCESS.is_set(),errors=DIAGNOSTIC_ERRORS.is_set(),workers=dict(DIAGNOSTIC_STATE))
        faulthandler.disable()
        if _CRASH_HANDLE is not None:_CRASH_HANDLE.close()
        if _STDERR_DUP is not None:
            try:os.dup2(_STDERR_DUP,2);os.close(_STDERR_DUP)
            except OSError:pass
        if _NATIVE_HANDLE is not None:_NATIVE_HANDLE.close()
        if _DIAGNOSTIC_MANAGER is not None:_DIAGNOSTIC_MANAGER.close()
        logging.shutdown();LOG.disabled=True
    atexit.register(shutdown)
    LOG.info("SESSION script=%s pid=%s python=%s executable=%s platform=%s cwd=%s",__file__,os.getpid(),sys.version,sys.executable,platform.platform(),Path.cwd())
    for package in ("numpy","opencv-python","opencv-python-headless","torch","torchvision","ultralytics"):
        try:version=importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:version="not installed"
        LOG.info("PACKAGE %s=%s",package,version)
    LOG.info("Initial resources %s",resource_snapshot())
    _DIAGNOSTIC_MANAGER.write_json('environment.json',{'python':sys.version,'executable':sys.executable,'platform':platform.platform(),
        'cwd':str(Path.cwd()),'script':str(Path(__file__).resolve()),'script_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'argv':DIAG.summary(sys.argv),'resources':resource_snapshot()})
    marker=Path(__file__).resolve().parent/'installed_release.json'
    if marker.is_file():
        try:LOG.info('INSTALLED_RELEASE %s',marker.read_text(encoding='utf-8-sig'))
        except OSError:LOG.exception('Cannot read release metadata')
    _DIAGNOSTIC_THREAD=threading.Thread(target=diagnostic_monitor,name="VideoAI-diagnostics",daemon=True)
    _DIAGNOSTIC_THREAD.start()
    print("Диагностические логи: "+str(LOG_DIRECTORY))


def ensure_torch_environment():
    """Select an existing working project environment before native imports."""
    import importlib.util
    if importlib.util.find_spec("torch") is not None:return
    candidates=[Path(__file__).resolve().parent/".venv"/"Scripts"/"python.exe",
                Path(r"D:\VideoAI\.venv\Scripts\python.exe")]
    current=Path(sys.executable).resolve()
    checked=set()
    for candidate in candidates:
        candidate=candidate.resolve()
        if candidate==current or candidate in checked or not candidate.is_file():continue
        checked.add(candidate)
        try:
            probe=DIAG.run_process([str(candidate),"-c","import torch"],capture_output=True,timeout=60,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        except (OSError,subprocess.TimeoutExpired):continue
        if probe.returncode==0:
            print("Перезапуск VideoAI через окружение с PyTorch: "+str(candidate),flush=True)
            launcher=candidate.with_name("pythonw.exe") if Path(sys.executable).stem.lower()=="pythonw" else candidate
            if not launcher.is_file():launcher=candidate
            raise SystemExit(DIAG.run_process([str(launcher),str(Path(__file__).resolve()),*sys.argv[1:]],creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)).returncode)
    python=str(current).replace("'","''")
    message=("Не установлен PyTorch в окружении Python:\n"+str(current)+
             "\nОкружение проекта с работающим PyTorch также не найдено."
             "\nВыполни в PowerShell:\n& '"+python+"' -m pip install torch torchvision --index-url https://download.pytorch.org/whl/cu126"
             "\nЕсли pip сообщает No matching distribution, нужна совместимая версия Python для этой сборки PyTorch.")
    print(message,flush=True)
    if os.name=="nt":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None,message,"VideoAI: требуется PyTorch",0x10)
        except Exception:pass
    raise SystemExit(1)


if __name__=="__main__":
    setup_diagnostics()
    ensure_torch_environment()
    if not DIAG.claim_instance(__file__):raise SystemExit(0)
diagnostic_stage("import cv2")

import cv2
diagnostic_stage("import numpy")
import numpy as np
diagnostic_stage("native imports ready")

cv2.setNumThreads(2)
ROOT = Path(r"D:\VideoAI")
INPUT = Path(r"D:\OneDrive\Орехово")
FINAL_OUTPUT = INPUT
WORK = ROOT / "output" / "analysis_logs_v5"
WEIGHTS = ROOT / "models" / "yolo11n.pt"
FFMPEG = ROOT / "ffmpeg" / "bin" / "ffmpeg.exe"
CAMERA_RULES = ROOT / "camera_rules.json"
SCHEMA_VERSION = 5


@dataclass
class Settings:
    detector_confidence: float = 0.20
    block_frames: int = 150
    merge_gap_seconds: float = 60.0
    inference_batch: int = 4
    preview_fps: float = 12.0



SETTINGS = Settings()


def duration(seconds):
    if seconds is None or not math.isfinite(seconds):
        return "--:--:--"
    seconds = max(0, int(seconds))
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def camera_key(source):
    prefix = source.stem.split("_", 1)[0]
    return str(source.parent.resolve()) + "/" + prefix


def read_rules(source):
    if not CAMERA_RULES.exists():
        return {"exits": [], "ignore": []}
    data = json.loads(CAMERA_RULES.read_text(encoding="utf-8"))
    if "fixed_camera" in data:return data["fixed_camera"]
    # Migrate the earlier per-filename rules for this fixed camera.
    rules=data.get(camera_key(source))
    if rules is None:rules=next((v for v in data.values() if isinstance(v,dict) and "exits" in v),{"exits":[],"ignore":[]})
    data["fixed_camera"]=rules
    atomic_json(CAMERA_RULES,data)
    return rules


def save_rules(source, rules):
    data = json.loads(CAMERA_RULES.read_text(encoding="utf-8")) if CAMERA_RULES.exists() else {}
    data["fixed_camera"] = rules
    data[camera_key(source)] = rules
    atomic_json(CAMERA_RULES, data)


def iou(a, b):
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[2], b[2]), min(a[3], b[3])
    intersection = max(0, x2-x1) * max(0, y2-y1)
    union = area(a) + area(b) - intersection
    return intersection / max(1e-8, union)


def area(box):
    return max(0, box[2]-box[0]) * max(0, box[3]-box[1])


def center(box):
    return ((box[0]+box[2])/2, (box[1]+box[3])/2)


def contains(box, point):
    return box[0] <= point[0] <= box[2] and box[1] <= point[1] <= box[3]


def clamp_box(box):
    return tuple(max(0.0, min(1.0, float(v))) for v in box)


@dataclass
class Detection:
    box: tuple
    confidence: float


class AutomaticPresence:
    """Confirm gaps only if a detection returns within the source-time window."""
    def __init__(self,settings,rules,fps):
        self.settings,self.rules,self.fps=settings,rules,fps
        self.active=False;self.last_seen=None;self.idx=-1;self.found=False
        self.people={};self.triggered=False
        self.segment_number=0;self.last_transition="Ожидание первого появления"
        self.gap_frames=max(0,int(math.floor(settings.merge_gap_seconds*fps+1e-9)))

    def snapshot(self):
        return {"active":self.active,"last_seen":self.last_seen,"idx":self.idx,"found":self.found,"segment_number":self.segment_number,"last_transition":self.last_transition}
    def restore(self,state):
        self.active=bool(state.get("active",False));self.last_seen=state.get("last_seen")
        self.idx=state.get("idx",-1);self.found=bool(state.get("found",False));self.triggered=False
        self.segment_number=state.get("segment_number",1 if self.active else 0)
        self.last_transition=state.get("last_transition","Продолжение сохранённого сегмента")
    def update(self,idx,detections):
        self.idx=idx;self.found=bool(detections);self.triggered=False;gap=None
        self.people={i:types.SimpleNamespace(box=d.box,identity=i,confirmed=True,departed=False,state="YOLO") for i,d in enumerate(detections,1)}
        if self.found:
            if self.active and self.last_seen is not None and idx-self.last_seen-1<=self.gap_frames:
                if idx>self.last_seen+1:
                    gap=(self.last_seen+1,idx-1)
                    self.last_transition=f"Возврат: объединение {(idx-self.last_seen-1)/self.fps:.0f} с; затем сброс ожидания"
            else:
                self.triggered=True;self.segment_number+=1
                self.last_transition=f"Переход к сегменту {self.segment_number}; ожидание сброшено"
            self.active=True;self.last_seen=idx
        elif self.active and self.last_seen is not None and idx-self.last_seen>self.gap_frames:
            self.active=False
            self.last_transition=f"Сегмент {self.segment_number} завершён; сброс 60 → 0 с; ожидание следующего"
        return gap
    def present(self):return self.found
    def pending(self):return self.active and not self.found
    def progress(self):
        elapsed=min(self.settings.merge_gap_seconds,max(0,(self.idx-self.last_seen)/self.fps)) if self.pending() else 0
        return {"phase":"waiting" if self.pending() else ("present" if self.found else "idle"),
                "seconds":elapsed,"limit":self.settings.merge_gap_seconds,"number":self.segment_number,
                "transition":self.last_transition}

    def reason(self):
        if self.found:return "Человек обнаружен — запись сегмента"
        if self.pending():
            left=max(0,math.ceil(self.settings.merge_gap_seconds-(self.idx-self.last_seen)/self.fps))
            return f"Человек не обнаружен. Ожидание возврата: {left} с по времени видео; промежуток пока не включён."
        if self.last_seen is None:return "Человека нет. Ожидание первого обнаружения."
        return "Человека нет. Предыдущий сегмент завершён на последнем кадре с человеком."


def quiet_beep():
    """One low-amplitude WAV asynchronously; no model or dependency required."""
    if os.name!="nt":return
    try:
        import winsound
        path=ROOT/"quiet_detection.wav"
        if not path.is_file():
            rate=22050;duration=.10
            samples=bytearray()
            for n in range(int(rate*duration)):
                envelope=math.sin(math.pi*n/(rate*duration))**2
                value=int(1200*envelope*math.sin(2*math.pi*880*n/rate))
                samples.extend(struct.pack("<h",value))
            with wave.open(str(path),"wb") as wav:
                wav.setnchannels(1);wav.setsampwidth(2);wav.setframerate(rate);wav.writeframes(bytes(samples))
        winsound.PlaySound(str(path),winsound.SND_FILENAME|winsound.SND_ASYNC|winsound.SND_NODEFAULT)
    except Exception:LOG.exception("Quiet beep failed")


class ModelActivityGate:
    """Independent inference readers; model construction/warmup is exclusive."""
    def __init__(self):
        self.condition=threading.Condition();self.readers=0;self.writer=False;self.waiting_writers=0
    @contextmanager
    def inference(self):
        with self.condition:
            while self.writer or self.waiting_writers:self.condition.wait(.1)
            self.readers+=1
        try:yield
        finally:
            with self.condition:self.readers-=1;self.condition.notify_all()
    @contextmanager
    def mutation(self):
        with self.condition:
            self.waiting_writers+=1
            try:
                while self.writer or self.readers:self.condition.wait(.1)
                self.writer=True
            finally:self.waiting_writers-=1
        try:yield
        finally:
            with self.condition:self.writer=False;self.condition.notify_all()


_MODEL_ACTIVITY=ModelActivityGate()


def drain_cuda(torch):
    synchronize=getattr(torch.cuda,'synchronize',None)
    if synchronize is not None:synchronize()


class CudaDetector:
    def __init__(self, settings,model=None):
        diagnostic_stage("import torch")
        import torch
        from ultralytics import YOLO
        from ultralytics.cfg import DEFAULT_CFG_DICT
        if not torch.cuda.is_available():
            raise RuntimeError(f"Нужна CUDA-сборка PyTorch. Сейчас: {torch.__version__}, CUDA={torch.version.cuda}.")
        LOG.info("CUDA torch=%s build_cuda=%s available=%s",torch.__version__,torch.version.cuda,torch.cuda.is_available())
        diagnostic_stage("CUDA model loading",weights=str(WEIGHTS))
        WEIGHTS.parent.mkdir(parents=True, exist_ok=True)
        # Detect API support once; do not emit deprecated options per frame.
        self.precision_args = {"quantize":16} if "quantize" in DEFAULT_CFG_DICT else {"half":True}
        self.model = model if model is not None else YOLO(str(WEIGHTS))
        DIAG.lifecycle("CUDA_MODEL_TRANSFER_BEGIN",worker=threading.current_thread().name)
        self.model.to("cuda:0")
        DIAG.lifecycle("CUDA_MODEL_TRANSFER_END",worker=threading.current_thread().name)
        self.warmed=False
        self.engine_shape=None;self.engine_model=None;self.engine_checked=set()
        self.max_batch=max(1,int(settings.inference_batch))
        self.torch=torch
        self.stream=torch.cuda.Stream(device=0)
        self.stream.wait_stream(torch.cuda.current_stream(device=0))
        self.settings = settings
        self.gpu_name = torch.cuda.get_device_name(0)
        LOG.info("CUDA ready gpu=%s precision=%s",self.gpu_name,self.precision_args)

    def detect(self,frame):return self.detect_batch([frame])[0]

    def detect_batch(self,frames):
        if len(frames)>self.max_batch:
            chunk_size=self.max_batch
            return [result for start in range(0,len(frames),chunk_size)
                    for result in self.detect_batch(frames[start:start+chunk_size])]
        try:
            shape=tuple(frames[0].shape[:2]) if hasattr(frames[0],'shape') else None
            padded_shape=((shape[0]+31)//32*32,(shape[1]+31)//32*32) if shape else None
            exclusive=not getattr(self,'warmed',False) or (padded_shape is not None and padded_shape not in getattr(self,'engine_checked',set()))
            scope=_MODEL_ACTIVITY.mutation() if exclusive else _MODEL_ACTIVITY.inference()
            with scope:
                if exclusive:
                    drain_cuda(self.torch)
                    DIAG.lifecycle('MODEL_WARMUP_BEGIN',shape=shape,worker=threading.current_thread().name)
                with self.torch.inference_mode(),self.torch.cuda.stream(self.stream):
                    output=self._detect_batch(frames)
                if exclusive:
                    drain_cuda(self.torch)
                    DIAG.lifecycle('MODEL_WARMUP_END',shape=shape,worker=threading.current_thread().name)
                self.warmed=True
                return output
        except self.torch.cuda.OutOfMemoryError:
            if len(frames)<=1:raise
            self.max_batch=max(1,len(frames)//2)
            LOG.warning("Batch reduced after CUDA OOM: %s",self.max_batch)
        # Retry outside the exception scope so failed tensors are released.
        return self.detect_batch(frames)

    def _detect_batch(self,frames):
        h,w=frames[0].shape[:2]
        ph,pw=(h+31)//32*32,(w+31)//32*32
        padded=[cv2.copyMakeBorder(frame,0,ph-h,0,pw-w,cv2.BORDER_CONSTANT,value=(114,114,114))
                if (ph,pw)!=(h,w) else frame for frame in frames]
        shape=(ph,pw)
        if shape not in self.engine_checked:
            self.engine_checked.add(shape)
            engine=ROOT/"engines"/f"{pw}x{ph}"/"yolo11n.engine"
            metadata=engine.with_suffix(".json")
            if engine.is_file() and metadata.is_file():
                try:
                    info=json.loads(metadata.read_text(encoding="utf-8"))
                    if (info.get("weights_size")==WEIGHTS.stat().st_size and
                        info.get("weights_mtime_ns")==WEIGHTS.stat().st_mtime_ns and
                        info.get("gpu")==self.gpu_name):
                        from ultralytics import YOLO
                        self.engine_model=YOLO(str(engine),task="detect");self.engine_shape=shape
                        LOG.info("Using TensorRT engine %s",engine)
                except Exception:LOG.warning("TensorRT unavailable; using PyTorch",exc_info=True)
        model=self.engine_model if self.engine_shape==shape else self.model
        if model is not self.model and len(frames)>2:
            return [value for start in range(0,len(frames),2)
                    for value in self._detect_batch(frames[start:start+2])]
        args=dict(imgsz=(ph,pw),rect=True,device="cuda:0",conf=self.settings.detector_confidence,
                  classes=[0],verbose=False,save=False)
        engine_input=padded+([padded[-1]]*(2-len(padded)) if model is not self.model and len(padded)<2 else [])
        try:results=model.predict(source=engine_input,**args,**self.precision_args)[:len(frames)]
        except Exception:
            if model is self.model:raise
            LOG.warning("TensorRT failed; fallback to PyTorch",exc_info=True)
            self.engine_model=None;self.engine_shape=None
            results=self.model.predict(source=padded,**args,**self.precision_args)
        output=[]
        for result in results:
            values=result.boxes.data.detach().cpu().tolist() if result.boxes is not None else []
            detections=[]
            for row in values:
                x1,y1,x2,y2=row[:4];box=clamp_box((x1/w,y1/h,x2/w,y2/h))
                if area(box)>0:detections.append(Detection(box,float(row[-2])))
            output.append(detections)
        if len(output)!=len(frames):raise RuntimeError("YOLO вернула неверное число результатов batch")
        return output


def source_relative(source):
    """Stable work identity, including files selected outside the default folder."""
    source=Path(source).resolve()
    try:return source.relative_to(INPUT.resolve())
    except ValueError:
        identity=hashlib.sha256(str(source).casefold().encode("utf-8")).hexdigest()[:16]
        return Path("selected_files")/identity/source.name


def collect_sources(selected=None):
    if selected is not None:
        source=Path(selected).resolve()
        if not source.is_file():raise RuntimeError("Не найден выбранный файл: "+str(source))
        if source.suffix.lower()!=".mp4":raise RuntimeError("Выбери видео MP4")
        if "_people_only" in source.stem.lower():raise RuntimeError("Выбран готовый people_only; выбери исходное видео")
        return [source]
    if not INPUT.is_dir():raise RuntimeError(f"Не найдена папка: {INPUT}")
    sources=[p.resolve() for p in INPUT.rglob("*") if p.is_file() and p.suffix.lower()==".mp4" and "_people_only" not in p.stem.lower()]
    random.shuffle(sources)
    # Resume saved analyses before starting untouched files; preserve random order within groups.
    sources.sort(key=lambda source: not source.with_suffix(".log").is_file())
    if not sources:raise RuntimeError("В папке нет входных MP4")
    return sources


def final_path(source):
    try:parent=Path(source).resolve().relative_to(INPUT.resolve()).parent
    except ValueError:return Path(source).resolve().with_name(source.stem+"_people_only.mp4")
    return (FINAL_OUTPUT/parent)/(source.stem+"_people_only.mp4")


def cleanup_completed_logs(target,final):
    """Only logs belonging to a fully completed recording; never progress/video."""
    paths=list(Path(target).rglob("*.log"))
    paths.append(Path(final).with_suffix(".log"))
    for path in paths:
        try:
            if path.is_file() and LOG_DIRECTORY is not None:
                folder=LOG_DIRECTORY/'ffmpeg';folder.mkdir(exist_ok=True)
                name=hashlib.sha256(str(path).encode('utf-8')).hexdigest()[:12]+'_'+path.name
                shutil.copyfile(path,folder/name)
                DIAG.event('FFMPEG_LOG_PRESERVED',source=path,copy=folder/name)
            path.unlink(missing_ok=True)
        except OSError:LOG.warning("Не удалось удалить лог завершённого видео: %s",path,exc_info=True)


class FrameStore:
    """The adjacent UTF-8 JSONL .log is authoritative; SQLite is a rebuildable index."""
    def __init__(self,source,settings,checkpoint=None,event=None):
        self.checkpoint=checkpoint or (lambda:None);self.event=event or (lambda *args,**kwargs:None)
        self.source=Path(source);self.journal_path=self.source.with_suffix('.log')
        self.target=WORK/source_relative(source);self.target.mkdir(parents=True,exist_ok=True)
        self.handle=None;self.last_sync=time.monotonic();self.last_commit=time.monotonic();self.fresh=False
        self.db=sqlite3.connect(self.target/'progress.sqlite3')
        self.db.execute('PRAGMA journal_mode=WAL');self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY,value TEXT)')
        self.db.execute('CREATE TABLE IF NOT EXISTS frames (idx INTEGER PRIMARY KEY,raw INTEGER,present INTEGER,valid INTEGER,reason TEXT,boxes TEXT)')
        self.db.execute('CREATE TABLE IF NOT EXISTS segments (start INTEGER PRIMARY KEY,end INTEGER,reason TEXT)')
        stat=self.source.stat()
        self.signature={'schema':SCHEMA_VERSION,'name':self.source.name,'size':stat.st_size,'mtime_ns':stat.st_mtime_ns,
                        'settings':{'detector_confidence':settings.detector_confidence,'merge_gap_seconds':settings.merge_gap_seconds},'weights':WEIGHTS.name}
        try:
            if self.journal_path.exists():
                self.handle=self.journal_path.open('r+b',buffering=0)
                self._replay()
            elif self.get('signature')==self.signature and self.get('complete'):
                # Already published successfully: no new adjacent log is needed.
                pass
            else:
                # Exclusive creation protects an unrelated existing .log.
                self.handle=self.journal_path.open('x+b',buffering=0);self.fresh=True
                self.db.execute('DELETE FROM frames');self.db.execute('DELETE FROM metadata');self.db.execute('DELETE FROM segments')
                self._append({'type':'header','format':'VideoAI-analysis-log','signature':self.signature,'source':str(self.source.resolve())},sync=True)
                self.set('signature',self.signature);self.db.commit()
        except BaseException:
            if self.handle:self.handle.close()
            self.db.close();raise

    def get(self,key,default=None):
        row=self.db.execute('SELECT value FROM metadata WHERE key=?',(key,)).fetchone()
        return json.loads(row[0]) if row else default
    def set(self,key,value):
        self.db.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)',(key,json.dumps(value,ensure_ascii=False)))
    def last(self):return self.db.execute('SELECT COALESCE(MAX(idx),-1) FROM frames').fetchone()[0]
    def _append(self,record,sync=False):
        if self.handle is None:raise RuntimeError('Журнал анализа закрыт')
        raw=(json.dumps(record,ensure_ascii=False,separators=(',',':'))+'\n').encode('utf-8')
        offset=0
        while offset<len(raw):
            written=self.handle.write(raw[offset:])
            if not written:raise OSError('Не удалось дописать журнал анализа')
            offset+=written
        if sync or time.monotonic()-self.last_sync>=1:
            clock=time.perf_counter();os.fsync(self.handle.fileno());self.last_sync=time.monotonic()
            DIAG.frame_event("JOURNAL_FSYNC",source=self.source,elapsed_ms=(time.perf_counter()-clock)*1000)
    def _apply_frame(self,row):
        gap=row.get('fill_gap')
        if gap is not None:
            self.db.execute('UPDATE frames SET present=1,reason=? WHERE idx>=? AND idx<=? AND valid=1',('Возврат человека в течение 60 секунд',gap[0],gap[1]))
        self.db.execute('INSERT INTO frames VALUES (?,?,?,?,?,?)',(row['idx'],row['raw'],row['present'],row['valid'],row['reason'],json.dumps(row['boxes'])))
        self.set('logic',row['logic'])
    def _replay(self):
        size=self.journal_path.stat().st_size;clock=time.monotonic();last_report=0.;expected=0
        def report(position,force=False):
            nonlocal last_report
            now=time.monotonic()
            if not force and now-last_report<.25:return
            last_report=now;rate=position/max(.001,now-clock)
            diagnostic_stage('journal replay',source=str(self.source),bytes=position,total_bytes=size,frames=expected)
            self.event('progress',phase='Восстановление журнала',done=position,total=size,rate=rate,
                       eta=(size-position)/max(1,rate),frames=expected)
            LOG.info('REPLAY_PROGRESS source=%s bytes=%s/%s frames=%s elapsed=%.3f',self.source,position,size,expected,now-clock)
        self.checkpoint();report(0,True)
        # FileIO.readline() on an unbuffered r+b handle may issue a read per byte.
        # Keep append durability unchanged and use a separate buffered reader for replay.
        with self.journal_path.open('rb',buffering=1024*1024) as reader:
            first=reader.readline()
            try:header=json.loads(first.decode('utf-8-sig'))
            except (ValueError,UnicodeError):raise RuntimeError('Рядом с видео уже есть другой или повреждённый .log: '+str(self.journal_path))
            if header.get('format')!='VideoAI-analysis-log' or header.get('signature')!=self.signature:
                raise RuntimeError('Журнал принадлежит другому видео или настройкам: '+str(self.journal_path))
            self.db.execute('DELETE FROM frames');self.db.execute('DELETE FROM metadata');self.db.execute('DELETE FROM segments')
            self.set('signature',self.signature);complete=False;records=0
            while True:
                if records%256==0:self.checkpoint();report(reader.tell())
                offset=reader.tell();line=reader.readline()
                if not line:break
                if not line.endswith(b'\n'):
                    self.handle.seek(offset);self.handle.truncate();os.fsync(self.handle.fileno())
                    LOG.warning('REPLAY_TRUNCATE_PARTIAL_LINE source=%s offset=%s removed=%s',self.source,offset,size-offset)
                    break
                try:row=json.loads(line.decode('utf-8'))
                except (ValueError,UnicodeError):raise RuntimeError('Повреждена полная строка журнала на байте '+str(offset))
                kind=row.get('type')
                if kind=='video':
                    self.set('fps',row['fps']);self.set('count',row['count'])
                elif kind=='frame':
                    if complete or row['idx']!=expected:raise RuntimeError('Нарушен порядок кадров в журнале')
                    self._apply_frame(row);expected+=1
                    if expected%1000==0:self.db.commit()
                elif kind=='drop':
                    if not complete or not 0<=row['idx']<expected:raise RuntimeError('Некорректная отметка нечитаемого кадра')
                    self.db.execute('UPDATE frames SET valid=0,present=0 WHERE idx=?',(row['idx'],))
                elif kind=='analysis_complete':
                    if row['count']!=self.get('count') or expected!=row['count']:raise RuntimeError('Журнал не содержит полного анализа')
                    complete=True;self.set('analysis_complete',True)
                else:raise RuntimeError('Неизвестный тип записи журнала: '+str(kind))
                records+=1
        self.checkpoint();self.db.commit();self.handle.seek(0,os.SEEK_END);report(size,True)
        LOG.info('REPLAY_COMPLETE source=%s checked=%s complete=%s bytes=%s elapsed=%.3f',self.source,expected,complete,size,time.monotonic()-clock)
    def video(self,fps,count):
        if self.get('count') is not None:
            if self.get('count')!=count or abs(self.get('fps')-fps)>.001:raise RuntimeError('Параметры видео изменились')
            return
        self._append({'type':'video','fps':fps,'count':count},sync=True)
        self.set('fps',fps);self.set('count',count);self.db.commit()
    def migrate_legacy(self,settings,fps,count,checkpoint,event):
        if not self.fresh:return
        legacy=ROOT/'output'/'auto_gap60_v4'/source_relative(self.source)/'progress.sqlite3'
        if not legacy.is_file():return
        old=sqlite3.connect(legacy.resolve().as_uri()+'?mode=ro',uri=True)
        try:
            def metadata(key,default=None):
                row=old.execute('SELECT value FROM metadata WHERE key=?',(key,)).fetchone()
                return json.loads(row[0]) if row else default
            signature=metadata('signature',{});previous=signature.get('settings',{})
            if (signature.get('size')!=self.signature['size'] or signature.get('mtime_ns')!=self.signature['mtime_ns']
                or previous.get('detector_confidence')!=settings.detector_confidence
                or previous.get('merge_gap_seconds')!=settings.merge_gap_seconds):return
            durable=min(count-1,metadata('record_checkpoint',{}).get('idx',-1))
            if durable<0:return
            event('status',text=f'Перенос прежнего прогресса в {self.journal_path.name}: {durable+1} кадров')
            logic=AutomaticPresence(settings,{},fps);expected=0
            for idx,raw,valid,boxes in old.execute('SELECT idx,raw,valid,boxes FROM frames WHERE idx<=? ORDER BY idx',(durable,)):
                checkpoint()
                if idx!=expected:raise RuntimeError('Прежний прогресс содержит пропуск кадров')
                detections=[Detection(tuple(item['box']),float(item['confidence'])) for item in json.loads(boxes)] if valid else []
                gap=logic.update(idx,detections)
                row={'type':'frame','idx':idx,'raw':int(bool(detections)),'present':int(logic.present()),'valid':valid,
                     'reason':logic.reason(),'boxes':[{'box':list(d.box),'confidence':d.confidence} for d in detections],
                     'logic':logic.snapshot(),'fill_gap':list(gap) if gap is not None else None}
                DIAG.frame_event("FRAME_DECISION",source=self.source,**row)
                self._append(row);self._apply_frame(row);expected+=1
                if expected%1000==0:self.db.commit()
            self.db.commit()
            if expected==count and metadata('analysis_complete',False):self.finish_analysis(count)
        finally:old.close()

    def record(self,idx,detections,logic,valid,gap):
        if idx!=self.last()+1:raise RuntimeError('Нарушена последовательность анализа')
        row={'type':'frame','idx':idx,'raw':int(bool(detections)),'present':int(logic.present()),'valid':int(valid),
             'reason':logic.reason(),'boxes':[{'box':list(d.box),'confidence':d.confidence} for d in detections],
             'logic':logic.snapshot(),'fill_gap':list(gap) if gap is not None else None}
        DIAG.frame_event("FRAME_DECISION",source=self.source,**row)
        self._append(row);self._apply_frame(row)
        if time.monotonic()-self.last_commit>=1:
            clock=time.perf_counter();self.db.commit();self.last_commit=time.monotonic()
            DIAG.frame_event("SQLITE_COMMIT",source=self.source,last_frame=idx,elapsed_ms=(time.perf_counter()-clock)*1000)
    def exclude_frame(self,idx):
        self._append({'type':'drop','idx':idx})
        self.db.execute('UPDATE frames SET valid=0,present=0 WHERE idx=?',(idx,));self.db.commit()

    def finish_analysis(self,count):
        if self.last()+1!=count:raise RuntimeError('Анализ ещё не завершён')
        self._append({'type':'analysis_complete','count':count},sync=True)
        self.set('analysis_complete',True);self.db.commit()
    def ranges(self):
        result=[]
        for idx, in self.db.execute('SELECT idx FROM frames WHERE present=1 AND valid=1 ORDER BY idx'):
            if result and idx==result[-1][1]+1:result[-1][1]=idx
            else:result.append([idx,idx])
        return result
    def export_csv(self):
        with (self.target/'frames.csv').open('w',encoding='utf-8-sig',newline='') as handle:
            writer=csv.writer(handle);writer.writerow(['frame_number','yolo_person','included','readable','reason'])
            for idx,raw,present,valid,reason in self.db.execute('SELECT idx,raw,present,valid,reason FROM frames ORDER BY idx'):
                writer.writerow([idx+1,raw,present,valid,reason])
        atomic_json(self.target/'segments.json',self.ranges())
    def mark_complete(self,frames):
        self.set('complete',True);self.set('output_frames',frames);self.db.commit()
        if self.handle is not None:
            os.fsync(self.handle.fileno());self.handle.close();self.handle=None
        self.journal_path.unlink(missing_ok=True)
    def flush(self):
        if self.handle is not None:os.fsync(self.handle.fileno())
        self.db.commit();self.last_commit=time.monotonic()

    def close(self):
        try:
            self.flush()
            if self.handle is not None:
                try:os.fsync(self.handle.fileno())
                finally:self.handle.close();self.handle=None
        finally:self.db.close()


def open_capture(source):
    if hasattr(cv2,"CAP_PROP_N_THREADS"):
        cap=cv2.VideoCapture(str(source),cv2.CAP_FFMPEG,[cv2.CAP_PROP_N_THREADS,2])
        if cap.isOpened():
            return cap
        cap.release()
    return cv2.VideoCapture(str(source))


class Stopped(Exception):
    pass


class NextFile(Exception):
    pass


_ENCODER_CACHE={}


def encoder_args(width,height):
    """Use NVENC only after an actual encode probe; otherwise use libx264."""
    key=(width,height)
    if key not in _ENCODER_CACHE:
        nvenc=["-c:v","h264_nvenc","-preset","p4","-tune","ll","-rc","vbr","-cq","20","-b:v","0"]
        try:
            probe=DIAG.run_process([str(FFMPEG),"-hide_banner","-loglevel","error","-f","lavfi",
                "-i",f"color=size={(width+1)//2*2}x{(height+1)//2*2}:rate=1","-frames:v","1",*nvenc,
                "-pix_fmt","yuv420p","-f","null","-"],capture_output=True,timeout=20,
                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
            available=probe.returncode==0
            if not available:LOG.info("NVENC probe failed; using CPU: %s",probe.stderr[-1000:])
        except (OSError,subprocess.TimeoutExpired):available=False
        _ENCODER_CACHE[key]=nvenc if available else ["-c:v","libx264","-preset","veryfast","-tune","zerolatency","-threads","2","-crf","20"]
        LOG.info("Assembly encoder: %s",_ENCODER_CACHE[key])
    return _ENCODER_CACHE[key]


class PartWriter:
    def __init__(self,path,width,height,fps):
        LOG.info("FFMPEG part=%s resolution=%sx%s fps=%s",path,width,height,fps)
        self.path=path
        self.log=path.with_suffix(".log").open("wb")
        self.process=DIAG.LoggedProcess([str(FFMPEG),"-hide_banner","-loglevel","error","-y",
            "-f","rawvideo","-pixel_format","bgr24","-video_size",f"{width}x{height}","-framerate",str(fps),"-i","pipe:0",
            "-an",*encoder_args(width,height),"-pix_fmt","yuv420p",
            "-vf","pad=ceil(iw/2)*2:ceil(ih/2)*2","-bf","0","-g","30","-movflags","+frag_every_frame+empty_moov+default_base_moof","-flush_packets","1",str(path)],stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=self.log,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))

    def write(self,frame):
        try:
            clock=time.perf_counter();raw=frame.tobytes();self.process.stdin.write(raw);self.process.stdin.flush()
            DIAG.frame_event("ENCODER_FRAME",part=self.path,bytes=len(raw),shape=getattr(frame,"shape",None),elapsed_ms=(time.perf_counter()-clock)*1000)
        except (BrokenPipeError,OSError) as error:
            raise RuntimeError(f"FFmpeg: {self.path.with_suffix('.log')}") from error

    def finish(self):
        self.process.stdin.close()
        code=self.process.wait();self.log.close()
        LOG.info("FFMPEG finished part=%s rc=%s",self.path,code)
        if code:
            raise RuntimeError(f"FFmpeg код {code}: {self.path.with_suffix('.log')}")

    def abort(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:self.process.wait(5)
            except subprocess.TimeoutExpired:self.process.kill();self.process.wait()
        try:self.process.stdin.close()
        except (OSError,BrokenPipeError):pass
        self.log.close()


class VideoAssembler:
    """Encode original selected frames only after the complete adjacent log exists."""
    def __init__(self,store,source,final,fps,settings,checkpoint,event):
        self.store,self.source,self.final,self.fps,self.settings=store,source,final,fps,settings
        self.checkpoint,self.event=checkpoint,event
        self.folder=store.target/'assembly';self.folder.mkdir(exist_ok=True)
    def wait_process(self,process):
        try:
            while process.poll() is None:
                self.checkpoint();time.sleep(.05)
            return process.returncode
        finally:
            if process.poll() is None:
                process.terminate()
                try:process.wait(timeout=5)
                except subprocess.TimeoutExpired:process.kill();process.wait()
    def probe(self,path):
        executable=FFMPEG.with_name('ffprobe.exe' if os.name=='nt' else 'ffprobe')
        if not executable.is_file():executable=Path(shutil.which('ffprobe') or str(executable))
        if not executable.is_file():raise RuntimeError('Нужен ffprobe рядом с ffmpeg')
        result=DIAG.run_process([str(executable),'-v','error','-show_streams','-of','json',str(path)],capture_output=True,text=True,timeout=30,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if result.returncode:raise RuntimeError('FFprobe: '+result.stderr[-1000:])
        return json.loads(result.stdout).get('streams',[])
    def assemble(self):
        if not self.store.get('analysis_complete'):raise RuntimeError('Сборка запрещена: анализ не завершён')
        ranges=self.store.ranges();total=sum(b-a+1 for a,b in ranges)
        if not total:
            self.checkpoint();self.store.export_csv();self.store.mark_complete(0)
            self.event('status',text='Людей нет; пустое видео не создаётся');return 0
        writer=None;cap=None;parts=[];written=0;part_frames=0;clock=time.monotonic()
        try:
            cap=open_capture(self.source)
            if not cap.isOpened():raise RuntimeError('Не удалось открыть видео для сборки')
            for left,right in ranges:
                self.checkpoint()
                if not cap.set(cv2.CAP_PROP_POS_FRAMES,left):raise RuntimeError('Не удалось перейти к кадру '+str(left))
                for idx in range(left,right+1):
                    self.checkpoint();ok,frame=cap.read()
                    if not ok:
                        self.store.exclude_frame(idx);cap.set(cv2.CAP_PROP_POS_FRAMES,idx+1)
                        LOG.warning('Пропущен нечитаемый кадр при сборке: %s',idx+1)
                        continue
                    if writer is None:
                        path=self.folder/f'part_{len(parts):08d}.mp4';h,w=frame.shape[:2]
                        writer=PartWriter(path,w,h,self.fps);parts.append(path);part_frames=0
                    writer.write(frame);written+=1;part_frames+=1
                    if part_frames>=self.settings.block_frames:writer.finish();writer=None
                    rate=written/max(.001,time.monotonic()-clock)
                    self.event('progress',phase='Сборка видео',done=written,total=total,rate=rate,eta=(total-written)/max(rate,.001))
            if writer is not None:writer.finish();writer=None
        finally:
            if writer is not None:writer.abort()
            if cap is not None:cap.release()
        self.checkpoint()
        ranges=self.store.ranges();total=sum(b-a+1 for a,b in ranges)
        if not written:
            self.store.export_csv();self.store.mark_complete(0);return 0
        if written!=total:raise RuntimeError('Количество записанных кадров не совпало с журналом')
        audio=any(stream.get('codec_type')=='audio' for stream in self.probe(self.source))
        raw=self.folder/'selected_audio.s16le'
        if audio:
            done=0;clock=time.monotonic()
            with raw.open('wb') as out:
                for left,right in ranges:
                    self.checkpoint();duration_seconds=(right-left+1)/self.fps
                    with (self.folder/'audio.log').open('ab') as log:
                        process=DIAG.LoggedProcess([str(FFMPEG),'-hide_banner','-loglevel','error','-nostdin','-ss',f'{left/self.fps:.9f}','-i',str(self.source),'-map','0:a:0','-vn','-af','apad','-t',f'{duration_seconds:.9f}','-ar','48000','-ac','2','-c:a','pcm_s16le','-f','s16le','pipe:1'],stdout=subprocess.PIPE,stderr=log,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                        try:
                            while True:
                                self.checkpoint();chunk=process.stdout.read(65536)
                                if not chunk:break
                                out.write(chunk)
                            if self.wait_process(process):raise RuntimeError('Ошибка сохранения звука: '+str(self.folder/'audio.log'))
                        finally:
                            process.stdout.close()
                            if process.poll() is None:process.kill();process.wait()
                    done+=right-left+1;rate=done/max(.001,time.monotonic()-clock)
                    self.event('progress',phase='Сохранение звука',done=done,total=total,rate=rate,eta=(total-done)/max(rate,.001))
        listing=self.folder/'concat.txt';listing.write_text(''.join(f"file '{path.name}'\n" for path in parts),encoding='utf-8')
        temporary=self.folder/'result.mp4'
        args=[str(FFMPEG),'-hide_banner','-loglevel','error','-nostdin','-y','-f','concat','-safe','0','-i',str(listing)]
        if audio:args+=['-f','s16le','-ar','48000','-ac','2','-i',str(raw),'-map','0:v:0','-map','1:a:0','-c:a','aac','-b:a','160k']
        else:args+=['-map','0:v:0','-an']
        args+=['-c:v','copy','-t',f'{written/self.fps:.9f}','-movflags','+faststart',str(temporary)]
        self.event('progress',phase='Финализация MP4',done=0,total=1,rate=0,eta=None)
        with (self.folder/'mux.log').open('wb') as log:
            process=DIAG.LoggedProcess(args,stdout=subprocess.DEVNULL,stderr=log,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
            if self.wait_process(process):raise RuntimeError('Ошибка завершения MP4: '+str(self.folder/'mux.log'))
        streams=self.probe(temporary)
        video=next((stream for stream in streams if stream.get('codec_type')=='video'),None)
        if video is None or int(video.get('nb_frames',-1))!=written:raise RuntimeError('Проверка количества кадров готового MP4 не пройдена')
        if audio and not any(stream.get('codec_type')=='audio' for stream in streams):raise RuntimeError('В готовом MP4 отсутствует звук')
        self.checkpoint();self.final.parent.mkdir(parents=True,exist_ok=True)
        staged=self.final.with_name(self.final.stem+'.publishing.mp4')
        try:
            with temporary.open('rb') as src,staged.open('wb') as dst:
                while True:
                    self.checkpoint();chunk=src.read(4*1024**2)
                    if not chunk:break
                    dst.write(chunk)
                dst.flush();os.fsync(dst.fileno())
            self.checkpoint();os.replace(staged,self.final)
        finally:staged.unlink(missing_ok=True)
        self.store.export_csv()
        atomic_json(self.store.target/'result.json',{'source':str(self.source),'output':str(self.final),'frames':written,'fps':self.fps,'audio':audio,'ranges':ranges})
        self.store.mark_complete(written)
        cleanup_completed_logs(self.store.target,self.final)
        # Encoded parts and PCM are reproducible from the source plus journal until success.
        shutil.rmtree(self.folder,ignore_errors=True)
        self.event('progress',phase='Финализация MP4',done=1,total=1,rate=0,eta=0)
        return written


class GPUInferenceOwner:
    """Only this thread constructs, uses and destroys the native detector."""
    def __init__(self,builder,max_batch=2):
        self.builder=builder;self.max_batch=max_batch;self.tasks=queue.Queue(maxsize=8)
        self.ready=threading.Event();self.closed=threading.Event();self.startup_error=None
        self.submit_lock=threading.Lock()
        self.thread=threading.Thread(target=self._serve,name='VideoAI-GPU-owner',daemon=True)
        self.thread.start();self.ready.wait()
        if self.startup_error is not None:raise self.startup_error
    def _serve(self):
        detector=None
        try:
            DIAG.lifecycle('GPU_OWNER_LOAD_BEGIN')
            detector=self.builder()
            DIAG.lifecycle('GPU_OWNER_LOAD_END')
        except BaseException as error:
            self.startup_error=error;LOG.exception('GPU_OWNER_LOAD_FAILED');return
        finally:self.ready.set()
        try:
            pending=None
            while True:
                task=pending if pending is not None else self.tasks.get()
                pending=None
                if task is None:break
                group=[task];frames=list(task[0]);deadline=time.monotonic()+.002
                while len(frames)<self.max_batch:
                    try:extra=self.tasks.get(timeout=max(.0001,deadline-time.monotonic()))
                    except queue.Empty:break
                    if extra is None:
                        # close() queues the sentinel after all submitted work.
                        pending=(None,None);break
                    same_shape=(getattr(extra[0][0],'shape',None)==getattr(frames[0],'shape',None))
                    if not same_shape or len(frames)+len(extra[0])>self.max_batch:
                        pending=extra;break
                    group.append(extra);frames.extend(extra[0])
                    if time.monotonic()>=deadline:break
                try:
                    clock=time.perf_counter()
                    DIAG.frame_event('GPU_OWNER_PREDICT_BEGIN',thread=threading.get_ident(),batch=len(frames),requests=len(group))
                    result=detector.detect_batch(frames)
                    if len(result)!=len(frames):raise RuntimeError('Нарушен размер GPU batch')
                    self.max_batch=getattr(detector,'max_batch',self.max_batch)
                    offset=0
                    for chunk,response in group:
                        response.put((True,result[offset:offset+len(chunk)]));offset+=len(chunk)
                    DIAG.frame_event('GPU_OWNER_PREDICT_END',thread=threading.get_ident(),batch=len(frames),requests=len(group),elapsed_ms=(time.perf_counter()-clock)*1000)
                except BaseException as error:
                    LOG.exception('GPU_OWNER_PREDICT_FAILED')
                    for chunk,response in group:response.put((False,error))
                if pending is not None and pending[0] is None:break
        finally:
            DIAG.lifecycle('GPU_OWNER_UNLOAD_BEGIN')
            detector=None
            DIAG.lifecycle('GPU_OWNER_UNLOAD_END')
    def predict(self,frames):
        response=queue.Queue(maxsize=1)
        with self.submit_lock:
            if self.closed.is_set():raise RuntimeError('GPU-обработчик остановлен')
            self.tasks.put((frames,response))
        while True:
            try:ok,value=response.get(timeout=.1);break
            except queue.Empty:
                if not self.thread.is_alive():raise RuntimeError('Поток GPU-обработчика неожиданно завершился')
        if not ok:raise value
        return value
    def close(self):
        with self.submit_lock:
            if self.closed.is_set():return
            self.closed.set();self.tasks.put(None)
        self.thread.join()


class QueuedDetector:
    def __init__(self,owner):self.owner=owner
    @property
    def max_batch(self):return self.owner.max_batch
    def detect_batch(self,frames):return self.owner.predict(frames)
    def detect(self,frame):return self.detect_batch([frame])[0]


class CudaDetectorFactory:
    def __init__(self,settings):
        # No deepcopy, no checkpoint load and no tensor operations in lane threads.
        self.owner=GPUInferenceOwner(lambda:CudaDetector(settings),settings.inference_batch)
    def __call__(self,lane):
        DIAG.event('CREATE_GPU_QUEUE_CLIENT',lane=lane+1,owner=self.owner.thread.name)
        return QueuedDetector(self.owner)
    def close(self):self.owner.close()


class DetectorService:
    """Retain the native model across Stop/Start; release only at app exit."""
    def __init__(self):self.factory=None;self.settings=None;self.lock=threading.Lock()
    def acquire(self,settings):
        with self.lock:
            if self.factory is None:
                self.factory=CudaDetectorFactory(settings);self.settings=asdict(settings)
            elif self.settings!=asdict(settings):
                raise RuntimeError('Настройки модели изменились. Перезапусти приложение для их применения.')
            else:DIAG.lifecycle('GPU_OWNER_REUSED',thread=self.factory.owner.thread.ident)
            return self.factory
    def close(self):
        with self.lock:
            if self.factory is not None:self.factory.close();self.factory=None


class CudaWorkerControl:
    def __init__(self,count=4):self.lock=threading.Lock();self.count=max(1,min(8,int(count)))
    def desired(self):
        with self.lock:return self.count
    def increase(self,count):
        count=max(1,min(8,int(count)))
        with self.lock:
            if count<self.count:return False
            self.count=count;return True


class FramePipeline:
    """Dynamically added private CUDA workers; bounded memory, ordered results."""
    def __init__(self,cap,start,count,detector_factory,checkpoint,control=None,event=None):
        self.cap,self.start,self.count=cap,start,count
        self.detector_factory,self.checkpoint=detector_factory,checkpoint
        self.control=control or CudaWorkerControl(4);self.event=event or (lambda *a,**kw:None)
        self.cancel=threading.Event();self.lock=threading.RLock();self.condition=threading.Condition(self.lock)
        self.capacity=threading.BoundedSemaphore(16)
        self.queues=[];self.workers=[];self.ready=set();self.results={};self.error=None;self.producer_done=False
        self.producer=None;self.last_report=None
    def report(self):
        with self.lock:
            ready=len(self.ready);started=len(self.workers);desired=self.control.desired()
            state=(ready,started,desired)
            if state==self.last_report:return
            self.last_report=state
        self.event('cuda_workers',ready=ready,started=started,requested=desired)
    def ensure_workers(self):
        with self.lock:
            if self.cancel.is_set() or self.producer_done:return
            while len(self.workers)<self.control.desired():
                lane=len(self.workers);self.queues.append(queue.Queue(maxsize=4))
                worker=threading.Thread(target=self.infer,args=(lane,),name=f'VideoAI-CUDA-{lane+1}')
                self.workers.append(worker);worker.start()
        self.report()
    def fail(self,error):
        with self.condition:
            if self.error is None:self.error=error
            self.condition.notify_all()
    def put(self,q,item):
        while not self.cancel.is_set():
            try:q.put(item,timeout=.1);return True
            except queue.Full:pass
        return False
    def decode(self):
        try:
            for idx in range(self.start,self.count):
                while not self.cancel.is_set():
                    if self.capacity.acquire(timeout=.1):break
                if self.cancel.is_set():return
                self.ensure_workers()
                diagnostic_stage('decode begin',frame=idx)
                clock=time.perf_counter();ok,frame=self.cap.read()
                DIAG.frame_event("DECODE_RESULT",frame=idx,readable=ok,shape=getattr(frame,"shape",None),elapsed_ms=(time.perf_counter()-clock)*1000)
                if not ok:self.cap.set(cv2.CAP_PROP_POS_FRAMES,idx+1)
                with self.lock:
                    # With 2 workers, indices 0/2/4 and 1/3/5 are separate lanes.
                    q=self.queues[idx%len(self.queues)]
                if not self.put(q,(idx,frame if ok else None)):return
            with self.lock:self.producer_done=True;queues=list(self.queues)
            for q in queues:self.put(q,None)
        except Exception as error:
            LOG.exception('DECODE THREAD FAILED');self.fail(error)
    def infer(self,lane):
        detector=None
        try:
            detector=self.detector_factory(lane)
            with self.lock:self.ready.add(lane)
            self.report()
            while not self.cancel.is_set():
                try:item=self.queues[lane].get(timeout=.1)
                except queue.Empty:continue
                if item is None:return
                batch=[item];end=False
                target=min(2,max(1,getattr(detector,'max_batch',1)))
                deadline=time.monotonic()+.005
                while len(batch)<target and not self.cancel.is_set():
                    try:extra=self.queues[lane].get(timeout=max(.0001,deadline-time.monotonic()))
                    except queue.Empty:break
                    if extra is None:end=True;break
                    batch.append(extra)
                    if time.monotonic()>=deadline:break
                valid=[(idx,frame) for idx,frame in batch if frame is not None]
                diagnostic_stage('CUDA batch begin',worker=lane+1,batch=len(valid))
                batch_clock=time.perf_counter()
                DIAG.frame_event('BATCH_INPUT',worker=lane+1,indices=[idx for idx,_ in valid],batch=len(valid),shape=getattr(valid[0][1],'shape',None) if valid else None)
                if valid:
                    if hasattr(detector,'detect_batch'):decisions=detector.detect_batch([frame for _,frame in valid])
                    else:decisions=[detector.detect(frame) for _,frame in valid]
                    if len(decisions)!=len(valid):raise RuntimeError('Нарушен размер batch')
                    found=dict(zip((idx for idx,_ in valid),decisions))
                else:found={}
                with self.condition:
                    for idx,frame in batch:self.results[idx]=(idx,frame,found.get(idx,[]))
                    self.condition.notify_all()
                diagnostic_stage('CUDA batch end',worker=lane+1,batch=len(batch))
                DIAG.frame_event('BATCH_OUTPUT',worker=lane+1,indices=[idx for idx,_ in batch],people={idx:len(found.get(idx,[])) for idx,_ in batch},elapsed_ms=(time.perf_counter()-batch_clock)*1000)
                if end:return
        except Exception as error:
            LOG.exception('CUDA THREAD FAILED worker=%s',lane+1);self.fail(error)
        finally:
            detector=None
            with self.lock:self.ready.discard(lane)
            self.report()
    def __enter__(self):
        self.ensure_workers()
        self.producer=threading.Thread(target=self.decode,name='VideoAI-decode');self.producer.start()
        return self
    def __iter__(self):
        for expected in range(self.start,self.count):
            while True:
                self.checkpoint();self.ensure_workers()
                with self.condition:
                    if self.error is not None:raise self.error
                    if expected in self.results:item=self.results.pop(expected);break
                    self.condition.wait(timeout=.1)
            self.capacity.release();yield item
    def __exit__(self,*exc):
        self.cancel.set()
        with self.condition:self.condition.notify_all()
        if self.producer is not None:self.producer.join()
        with self.lock:workers=list(self.workers)
        for worker in workers:worker.join()


class CoolerBoostController:
    def __init__(self,event):
        self.event=event
        self.script=Path(__file__).resolve().with_name("cooler_boost_control.ps1")
        self.state=ROOT/"cooler_boost_state.json"
        self.attempted=False
    def call(self,action):
        if os.name!="nt":raise RuntimeError("Cooler Boost: нужен Windows")
        if not self.script.is_file():raise RuntimeError("Рядом со скриптом нужен cooler_boost_control.ps1")
        executable=shutil.which("powershell.exe") or str(Path(os.environ.get("SystemRoot",r"C:\Windows"))/"System32"/"WindowsPowerShell"/"v1.0"/"powershell.exe")
        args=[executable,"-NoProfile","-STA","-ExecutionPolicy","Bypass","-File",str(self.script),"-Action",action,"-StatePath",str(self.state),"-OwnerProcessId",str(os.getpid())]
        LOG.info("Cooler Boost action=%s",action)
        result=DIAG.run_process(args,capture_output=True,text=True,encoding="utf-8-sig",errors="replace",timeout=60,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        LOG.info("Cooler Boost rc=%s stdout=%s stderr=%s",result.returncode,result.stdout[-4000:],result.stderr[-2000:])
        try:data=json.loads(result.stdout.strip().lstrip("\ufeff"))
        except ValueError:raise RuntimeError((result.stderr or result.stdout or "Пустой ответ PowerShell")[-600:])
        if result.returncode or data.get("status")=="error":raise RuntimeError(data.get("message",result.stderr))
        return data
    def enable(self):
        self.attempted=True
        self.event("cooler",text="Cooler Boost: включение и сохранение прежнего режима...")
        try:
            data=self.call("Enable")
            self.event("cooler",text="Cooler Boost включён; прежний режим будет восстановлен" if data.get("changed") else "Cooler Boost уже включён; после обработки останется включённым")
        except (OSError,RuntimeError,subprocess.SubprocessError) as error:
            LOG.warning("Cooler Boost enable failed",exc_info=True)
            self.event("cooler",text="Cooler Boost: "+str(error)+". Видео обрабатывается с текущим охлаждением.")
    def restore(self):
        if not self.attempted:return
        self.event("cooler",text="Cooler Boost: восстановление прежнего режима...")
        try:
            data=self.call("Restore")
            self.event("cooler",text="Cooler Boost: прежний режим восстановлен" if data.get("status")=="restored" else "Cooler Boost: режим не изменялся")
        except (OSError,RuntimeError,subprocess.SubprocessError) as error:
            LOG.error("Cooler Boost restore failed; state retained: %s",self.state,exc_info=True)
            self.event("cooler",text="Не удалось восстановить охлаждение: "+str(error)+". Состояние сохранено в "+str(self.state))


class Analyzer(threading.Thread):
    """Ordered analysis journal, dynamically expandable CUDA pool, deferred assembly."""
    def __init__(self, events, commands, stop, pause, settings, selected_file=None, cooler_boost=False, cuda_workers=4, detector_service=None):
        super().__init__(name="VideoAI-analysis",daemon=False)
        self.events,self.commands,self.stop,self.pause=events,commands,stop,pause
        self.settings=settings
        self.selected_file=selected_file
        self.skip=threading.Event();self.skip_target=None
        self.worker_control=CudaWorkerControl(cuda_workers)
        self.cooler_boost=bool(cooler_boost)
        self.cooler=CoolerBoostController(self.event)
        self.detector_factory=None;self.detector_service=detector_service
        self.history=deque(maxlen=1)
        self.last_preview=0
        self.preview_enabled=threading.Event();self.preview_enabled.set()
        self.current_store=None;self.last_progress=0
        self.source=None
        self.rules={"exits":[],"ignore":[]}
        self.pause_reason = ""

    def event(self,kind,**values):
        if kind!="frame":DIAG.event("EVENT",event_kind=kind,**values)
        if kind=="error":LOG.error("ANALYSIS_ERROR %s",values)
        packet={"kind":kind,**values}
        if kind=="frame":
            # Replace the pending preview instead of accumulating stale frames.
            with self.events.mutex:
                for pos in range(len(self.events.queue)-1,-1,-1):
                    if self.events.queue[pos].get("kind")=="frame":
                        self.events.queue[pos]=packet
                        return
        try:self.events.put_nowait(packet)
        except queue.Full:
            # Preserve lifecycle notifications; frame decisions live in SQLite.
            if kind in ("source", "error", "done", "worker_finished", "beep", "segment", "file_complete", "cooler", "file_skipped", "cuda_workers"):
                try:self.events.get_nowait()
                except queue.Empty:pass
                try:self.events.put_nowait(packet)
                except queue.Full:pass

    def request_next(self,source):
        if self.source is not None and source==str(self.source):
            self.skip_target=source;self.skip.set();self.pause.clear();return True
        return False

    def set_cuda_workers(self,count):
        accepted=self.worker_control.increase(count)
        if accepted:self.event('cuda_workers',requested=self.worker_control.desired(),ready=None,started=None)
        return accepted

    def checkpoint(self):
        if (self.stop.is_set() or self.pause.is_set() or self.skip.is_set()) and self.current_store is not None:
            self.current_store.flush()
        if self.stop.is_set():raise Stopped()
        if self.skip.is_set() and self.skip_target==str(self.source):raise NextFile()
        while self.pause.is_set():
            self.event("status",text=self.pause_reason or "Пауза; текущий файл сохранён")
            if self.stop.wait(.2):raise Stopped()
            if self.skip.is_set() and self.skip_target==str(self.source):raise NextFile()

    def preview(self,frame,idx,fps,logic,detections,phase="Анализ",force=False):
        now=time.monotonic()
        if not self.preview_enabled.is_set():return
        if not force and now-self.last_preview<1/max(1,self.settings.preview_fps):return
        h,w=frame.shape[:2]
        scale=min(1,800/w,450/h)
        thumb=cv2.resize(frame,(max(1,round(w*scale)),max(1,round(h*scale)))) if scale<1 else frame
        ok,jpeg=cv2.imencode(".jpg",thumb,[cv2.IMWRITE_JPEG_QUALITY,70])
        if not ok:return
        item={"idx":idx,"time":idx/fps,"jpeg":jpeg.tobytes(),"present":logic.present(),"pending":logic.pending(),"segment":logic.progress(),
              "reason":logic.reason(),"boxes":[{"box":list(p.box),"id":p.identity,"confirmed":p.confirmed,"state":p.state} for p in logic.people.values() if not p.departed],
              "detections":[{"box":list(d.box),"confidence":d.confidence} for d in detections]}
        if self.history and self.history[-1]["idx"]==idx:self.history[-1]=item
        else:self.history.append(item)
        now=time.monotonic()
        self.event("frame",source=str(self.source),phase=phase,frame=item,history=list(self.history))
        self.last_preview=now

    def apply_commands(self,logic,idx,store):
        while True:
            try:command=self.commands.get_nowait()
            except queue.Empty:break
            if command[0]=="rules" and len(command)>2 and command[2]!=str(self.source):
                continue
            if command[0]=="rules":
                self.rules=command[1];logic.rules=self.rules
                store.set("rules",self.rules);store.db.commit()

    def run(self):
        SESSION_SUCCESS.clear()
        ROOT.mkdir(parents=True,exist_ok=True)
        try:
            if not FFMPEG.is_file():raise RuntimeError(f"Не найден FFmpeg: {FFMPEG}")
            LOG.info("ANALYSIS start settings=%s selected_file=%s input=%s work=%s",asdict(self.settings),self.selected_file,INPUT,WORK)
            sources=collect_sources(self.selected_file)
            LOG.info("INPUT files=%s",[str(p) for p in sources])
            self.checkpoint()
            if self.cooler_boost:self.cooler.enable()
            self.checkpoint()
            LOG.info("MODE adjacent analysis logs, assemble only after complete analysis, dynamic CUDA workers")
            self.event("status",text="Загрузка YOLO11n на CUDA...")
            import torch
            if not torch.cuda.is_available():raise RuntimeError("Нужна CUDA-сборка PyTorch")
            torch.set_num_threads(2)
            self.detector_factory=(self.detector_service.acquire(self.settings) if self.detector_service is not None else CudaDetectorFactory(self.settings))
            self.event("device",text=torch.cuda.get_device_name(0)+"; один владелец YOLO, очередь batch")
            skipped=0
            for number,source in enumerate(sources,1):
                self.source=None;self.skip.clear();self.skip_target=None
                self.checkpoint()
                self.source=source
                while True:
                    try:
                        self.process(source,number,len(sources))
                        break
                    except NextFile:
                        skipped+=1;self.skip.clear();self.skip_target=None
                        self.event("file_skipped",text="Файл отложен, прогресс сохранён: "+str(source.with_suffix(".log")))
                        break
                    except Stopped:raise
                    except Exception as error:
                        LOG.exception("FILE FAILED source=%s state=%s",source,dict(DIAGNOSTIC_STATE))
                        (ROOT/"last_error.log").write_text(traceback.format_exc(),encoding="utf-8")
                        self.pause_reason=f"Ошибка в {source.name}: {error}. Исправь причину и нажми «Продолжить». Файл не сменится."
                        self.pause.set()
                        self.event("status",text=self.pause_reason)
                        try:self.checkpoint()
                        except NextFile:
                            skipped+=1;self.skip.clear();self.skip_target=None
                            self.event("file_skipped",text="Файл отложен, журнал сохранён")
                            break
                        self.pause_reason=""
            self.event("done",text=f"Обход завершён. Готово: {len(sources)-skipped}; отложено: {skipped}. Журналы отложенных файлов сохранены.")
            if not skipped:SESSION_SUCCESS.set()
        except Stopped:
            self.event("done",text="Остановлено. Прогресс сохранён; следующий запуск продолжит этот файл")
        except Exception as error:
            LOG.exception("ANALYZER FAILED")
            (ROOT/"last_error.log").write_text(traceback.format_exc(),encoding="utf-8")
            self.event("error",text=str(error))
        finally:
            try:self.cooler.restore()
            finally:
                if self.detector_factory is not None and self.detector_service is None:self.detector_factory.close()
                self.detector_factory=None
                self.event("worker_finished")

    def process(self,source,number,total_files):
        self.rules=read_rules(source);self.history.clear()
        self.event('source',source=str(source),number=number,total=total_files,rules=self.rules)
        store=FrameStore(source,self.settings,self.checkpoint,self.event);cap=None
        self.current_store=store;self.last_progress=0;self.last_preview=0
        try:
            final=final_path(source)
            if store.get('complete') and (store.get('output_frames',0)==0 or (final.is_file() and final.stat().st_size>0)):
                cleanup_completed_logs(store.target,final)
                self.event('file_complete');self.event('status',text='Уже завершён: '+source.name);return
            cap=open_capture(source)
            if not cap.isOpened():raise RuntimeError('Не удалось открыть видео')
            fps=cap.get(cv2.CAP_PROP_FPS);count=int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            if not math.isfinite(fps) or fps<=0 or count<=0:raise RuntimeError('Не удалось определить FPS/число кадров')
            store.video(fps,count)
            store.migrate_legacy(self.settings,fps,count,self.checkpoint,self.event)
            if not store.get('analysis_complete'):
                logic=AutomaticPresence(self.settings,self.rules,fps);logic.restore(store.get('logic',{}))
                start=store.last()+1
                if not cap.set(cv2.CAP_PROP_POS_FRAMES,start):raise RuntimeError('Не удалось перейти к сохранённому кадру')
                self.event('status',text=f'Анализ с кадра {start+1}. Прогресс: {store.journal_path}')
                clock=time.monotonic()
                with FramePipeline(cap,start,count,self.detector_factory,self.checkpoint,self.worker_control,self.event) as pipeline:
                    for idx,frame,detections in pipeline:
                        self.checkpoint();self.apply_commands(logic,idx,store)
                        raw_count=len(detections)
                        detections=[d for d in detections if not any(contains(zone,center(d.box)) for zone in self.rules.get('ignore',[]))]
                        DIAG.frame_event("ZONE_FILTER",source=source,frame=idx,raw=raw_count,accepted=len(detections),ignored=raw_count-len(detections))
                        gap=logic.update(idx,detections if frame is not None else [])
                        if gap is not None:
                            logic.last_transition=f'Объединены {(gap[1]-gap[0]+1)/fps:.0f} с; ожидание сброшено к 0 с'
                        store.record(idx,detections,logic,frame is not None,gap)
                        if logic.triggered:self.event('beep')
                        if frame is not None:self.preview(frame,idx,fps,logic,detections)
                        rate=(idx-start+1)/max(.001,time.monotonic()-clock)
                        now=time.monotonic()
                        if now-self.last_progress>=.1 or idx+1==count:
                            self.event('progress',phase='Анализ и запись',done=idx+1,total=count,rate=rate,eta=(count-idx-1)/max(.001,rate))
                            self.event('segment',**logic.progress())
                            self.last_progress=now
                store.finish_analysis(count)
                self.event('segment',**logic.progress(),phase_override='closed',seconds_override=0,transition_override='Анализ завершён; хвост ожидания исключён; сборка MP4')
            cap.release();cap=None
            self.checkpoint()
            self.event('status',text='Анализ завершён. Сборка видео и исходного звука по журналу...')
            VideoAssembler(store,source,final,fps,self.settings,self.checkpoint,self.event).assemble()
            self.event('file_complete');self.event('status',text='Готово: '+str(final))
        finally:
            if cap is not None:cap.release()
            try:store.close()
            finally:self.current_store=None


class ProgressState:
    """Independent batch progress and a fixed source-time, 60-second scale."""
    def __init__(self):self.reset()
    def reset(self):
        self.file_number=0;self.total_files=1;self.file_fraction=0.;self.overall=0.
        self.phase="Ожидание запуска";self.done=0;self.total=0;self.rate=0.;self.eta=None;self.restored_frames=0
        self.segment={"phase":"idle","seconds":0.,"limit":60.,"number":0,"transition":"Ожидание первого появления"}
    def source(self,number,total):
        self.file_number=number;self.total_files=max(1,total);self.file_fraction=0.
        self.phase="Подготовка";self.done=0;self.total=0;self.rate=0.;self.eta=None;self.restored_frames=0
        self.segment={"phase":"idle","seconds":0.,"limit":60.,"number":0,"transition":"Новый файл; ожидание сброшено"}
        self.advance(0.)
    @property
    def display_fraction(self):
        if self.phase=="Восстановление журнала":return min(1.,self.done/max(1,self.total))
        return self.file_fraction

    def advance(self,fraction):
        self.file_fraction=max(self.file_fraction,min(1.,max(0.,fraction)))
        self.overall=max(self.overall,((max(1,self.file_number)-1)+self.file_fraction)/self.total_files)
    def progress(self,event):
        phase=event["phase"]
        # Gap work belongs exclusively to the second bar, never the batch bar.
        if phase=="Добавление промежутка":return
        ratio=min(1.,max(0.,event["done"]/max(1,event["total"])))
        self.phase=phase;self.done=event["done"];self.total=event["total"]
        self.rate=event.get("rate",0.);self.eta=event.get("eta");self.restored_frames=event.get("frames",0)
        if phase=="Анализ и запись":self.advance(.80*ratio)
        elif phase=="Сборка видео":self.advance(.80+.14*ratio)
        elif phase=="Сохранение звука":self.advance(.94+.04*ratio)
        elif phase=="Финализация MP4":self.advance(.98+.02*ratio)
    def segment_event(self,event):
        self.segment={key:event.get(key,self.segment[key]) for key in self.segment}
        for key in ("phase","seconds","transition"):
            if key+"_override" in event:self.segment[key]=event[key+"_override"]
    def segment_work(self,event):
        self.segment["phase"]="joining"
        self.segment["seconds"]=min(self.segment["limit"],event["done"]/max(.001,event["fps"]))
        self.segment["transition"]=f"Объединение промежутка: {event['done']}/{event['total']} кадров   ETA {duration(event.get('eta'))}"
    def complete(self):self.phase="Готово";self.advance(1.)


class Application:
    def __init__(self):
        import tkinter as tk
        from tkinter import ttk
        self.tk,self.ttk=tk,ttk
        self.root=tk.Tk();self.root.report_callback_exception=self.gui_exception
        self.root.title("VideoAI — автоматические сегменты")
        self.root.geometry("1120x920");self.root.minsize(1000,820)
        self.events=queue.Queue(maxsize=12);self.commands=queue.Queue()
        self.stop=threading.Event();self.pause=threading.Event()
        self.worker=None;self.closing=False;self.detector_service=DetectorService()
        self.close_origin=None;self.last_input=None
        self.diagnostic_results=queue.Queue();self.diagnostic_export_running=False
        self.current=None;self.history=[];self.latest_history=[];self.live=True;self.index=0
        self.file_source=None
        self.selected_file=None
        self.rules={"exits":[],"ignore":[]};self.draw_mode=None;self.drag_start=None;self.image_bounds=None
        self.photo=None
        self.dirty=False;self.guard=False
        toolbar=ttk.Frame(self.root);toolbar.pack(fill="x",padx=8,pady=5)
        self.start_button=ttk.Button(toolbar,text="Начать / продолжить",command=self.start);self.start_button.pack(side="left")
        self.pause_button=ttk.Button(toolbar,text="Пауза",command=self.toggle_pause);self.pause_button.pack(side="left",padx=4)
        ttk.Button(toolbar,text="Остановить",command=self.request_stop).pack(side="left",padx=4)
        self.next_file_button=ttk.Button(toolbar,text="Перейти к следующему файлу",command=self.next_file,state="disabled")
        self.next_file_button.pack(side="left",padx=4)
        self.live_button=ttk.Button(toolbar,text="Прямой эфир: включён",command=self.go_live)
        self.live_button.pack(side="left",padx=4)
        self.cooler_enabled=tk.BooleanVar(value=False)
        self.cooler_enabled.trace_add("write",lambda *args:DIAG.event("UI_COOLER_SETTING",enabled=self.cooler_enabled.get()))
        self.file_label=ttk.Label(self.root,text="Один файл за раз. Вход: "+str(INPUT));self.file_label.pack(fill="x",padx=8)
        file_tools=ttk.Frame(self.root);file_tools.pack(fill="x",padx=8,pady=3)
        self.cooler_check=ttk.Checkbutton(file_tools,text="Cooler Boost",variable=self.cooler_enabled)
        self.cooler_check.pack(side="left",padx=(0,8))
        self.choose_button=ttk.Button(file_tools,text="Выбрать MP4…",command=self.choose_file);self.choose_button.pack(side="left")
        self.folder_button=ttk.Button(file_tools,text="Все файлы папки",command=self.choose_folder);self.folder_button.pack(side="left",padx=4)
        self.mode_label=ttk.Label(file_tools,text="Вся папка");self.mode_label.pack(side="left",padx=8)
        ttk.Label(file_tools,text="Потоки подачи:").pack(side="left",padx=(8,2))
        self.cuda_count=tk.IntVar(value=4)
        self.cuda_spin=ttk.Spinbox(file_tools,from_=1,to=8,width=3,textvariable=self.cuda_count)
        self.cuda_spin.pack(side="left")
        self.deep_trace=self.tk.BooleanVar(value=DIAG.DEEP_TRACE.is_set())
        self.deep_trace.trace_add("write",lambda *args:DIAG.set_deep_trace(self.deep_trace.get()))
        ttk.Checkbutton(file_tools,text="Трассировка функций",variable=self.deep_trace).pack(side="left",padx=6)
        self._cuda_count_changing=False
        self.cuda_count.trace_add("write",self.cuda_count_changed)
        self.progress_label=ttk.Label(self.root,text="Ожидание запуска");self.progress_label.pack(fill="x",padx=8)
        self.bar=tk.Canvas(self.root,height=12,bg="#555555",highlightthickness=0);self.bar.pack(fill="x",padx=8,pady=3)
        self.progress_state=ProgressState()
        self.fraction=0
        self.segment_draw_key=None
        self.bar.bind("<Configure>",lambda event:self.draw_bar())
        self.segment_label=ttk.Label(self.root,text="Минутный сегмент   ожидание 0 / 60 с");self.segment_label.pack(fill="x",padx=8)
        self.segment_bar=tk.Canvas(self.root,height=48,bg="#eeeeee",highlightthickness=0);self.segment_bar.pack(fill="x",padx=8,pady=3)
        self.segment_transition=ttk.Label(self.root,text="Ожидание первого появления");self.segment_transition.pack(fill="x",padx=8)
        self.segment_bar.bind("<Configure>",lambda event:self.draw_segment_bar())
        self.verdict=tk.Label(self.root,text="Зелёная — человек; жёлтая — ожидание возврата до 60 с; красная — пусто",anchor="w",font=("Segoe UI",11));self.verdict.pack(fill="x",padx=8)
        self.reason=ttk.Label(self.root,text="",wraplength=1080);self.reason.pack(fill="x",padx=8)
        self.canvas=tk.Canvas(self.root,bg="#151515",height=180,highlightthickness=0);self.canvas.pack(fill="both",expand=True,padx=8,pady=5)
        self.canvas.bind("<Configure>",lambda event:self.mark_dirty())
        self.canvas.bind("<ButtonPress-1>",self.begin_region);self.canvas.bind("<B1-Motion>",self.move_region);self.canvas.bind("<ButtonRelease-1>",self.end_region)
        tools=ttk.Frame(self.root);tools.pack(fill="x",padx=8)
        ttk.Button(tools,text="Статичное фото / предмет",command=lambda:self.set_draw_mode("ignore")).pack(side="left",padx=3)
        ttk.Button(tools,text="Очистить зоны",command=self.clear_regions).pack(side="left",padx=3)
        self.diagnostic_button=ttk.Button(tools,text="Сохранить диагностику…",command=self.export_diagnostics)
        self.diagnostic_button.pack(side="right",padx=3)
        self.status=ttk.Label(self.root,text="Автоматическая запись. Возврат в течение 60 с объединяет сегмент. Число потоков подачи можно увеличивать во время анализа.",wraplength=1080);self.status.pack(fill="x",padx=8)
        self.lm_label=ttk.Label(self.root,text="MP4 со звуком создаётся только после полного анализа. При остановке или пропуске сохраняется журнал рядом с исходником.",wraplength=1080);self.lm_label.pack(fill="x",padx=8,pady=3)
        self.cooler_label=ttk.Label(self.root,text="Cooler Boost: MSI Center 2.0.77.0; восстановление прежнего режима после остановки",wraplength=1080)
        self.cooler_label.pack(fill="x",padx=8,pady=3)
        self.root.protocol("WM_DELETE_WINDOW",lambda:self.close(origin="WM_DELETE_WINDOW"))
        self.root.bind_all("<ButtonPress>",self.record_window_input,add="+")
        self.root.bind_all("<Alt-KeyPress-F4>",self.record_window_input,add="+")
        self.root.bind("<Destroy>",self.root_destroyed,add="+")
        DIAG.watch_tk(self.root)
        self.root.after(1,self.tick)

    def gui_exception(self,kind,error,tb):
        LOG.critical("TK CALLBACK FAILED",exc_info=(kind,error,tb))
        self.stop.set();self.pause.clear()
        try:self.status.config(text="Ошибка интерфейса. Лог: "+str(LOG_DIRECTORY))
        except Exception:pass

    def request_stop(self):
        DIAG.event('UI_STOP',source=self.file_source)
        self.stop.set();self.pause.clear()

    def export_diagnostics(self):
        if self.diagnostic_export_running:return
        from tkinter import filedialog
        destination=filedialog.asksaveasfilename(parent=self.root,title='Сохранить диагностику VideoAI',
            initialdir=str(ROOT),initialfile='VideoAI-diagnostics-'+datetime.now().strftime('%Y%m%d-%H%M%S')+'.zip',
            defaultextension='.zip',filetypes=[('Диагностика ZIP','*.zip')])
        if not destination:return
        DIAG.event('UI_EXPORT_DIAGNOSTICS',destination=destination)
        self.diagnostic_export_running=True;self.diagnostic_button.config(state='disabled')
        self.status.config(text='Собираю диагностику в фоне; анализ продолжается...')
        def collect():
            try:
                if _DIAGNOSTIC_MANAGER is None:raise RuntimeError('Диагностический лог ещё не создан')
                result=_DIAGNOSTIC_MANAGER.export(destination);self.diagnostic_results.put((True,result))
            except Exception as error:
                LOG.exception('DIAGNOSTICS_EXPORT_FAILED');self.diagnostic_results.put((False,str(error)))
        threading.Thread(target=collect,name='VideoAI-diagnostic-export',daemon=False).start()

    def mark_dirty(self):self.dirty=True

    def choose_file(self):
        if self.worker and self.worker.is_alive():return
        from tkinter import filedialog
        filename=filedialog.askopenfilename(parent=self.root,title="Выбери исходное видео MP4",
            initialdir=str(INPUT if INPUT.is_dir() else ROOT),
            filetypes=[("Видео MP4","*.mp4"),("Все файлы","*.*")])
        DIAG.event("UI_FILE_SELECTED",filename=filename)
        if not filename:return
        try:source=collect_sources(filename)[0]
        except RuntimeError as error:self.status.config(text=str(error));return
        self.selected_file=source
        self.mode_label.config(text="Режим: один файл")
        self.file_label.config(text="Выбран: "+str(source))
        self.status.config(text="Нажми «Начать / продолжить». Готовое видео: "+str(final_path(source)))

    def choose_folder(self):
        if self.worker and self.worker.is_alive():return
        self.selected_file=None
        self.mode_label.config(text="Режим: вся папка")
        self.file_label.config(text="Вход: "+str(INPUT))
        self.status.config(text="Нажми «Начать / продолжить» для обработки всей папки")

    def start(self):
        if self.worker and self.worker.is_alive():
            self.pause.clear();self.pause_button.config(text="Пауза");return
        try:worker_count=max(1,min(8,int(self.cuda_count.get())))
        except (ValueError,TypeError,self.tk.TclError):
            self.status.config(text="Укажи число потоков подачи от 1 до 8");return
        self.cuda_count.set(worker_count)
        self.progress_state.reset();self.refresh_progress()
        LOG.info("GUI start selected=%s",self.selected_file)
        self.stop.clear();self.pause.clear()
        settings=Settings(**asdict(SETTINGS))
        self.worker=Analyzer(self.events,self.commands,self.stop,self.pause,settings,self.selected_file,self.cooler_enabled.get(),worker_count,self.detector_service)
        self.next_file_button.config(state="normal")
        self.start_button.config(state="disabled")
        self.choose_button.config(state="disabled");self.folder_button.config(state="disabled");self.cooler_check.config(state="disabled")
        if not self.live:self.worker.preview_enabled.clear()
        self.worker.start()

    def next_file(self):
        if self.worker and self.worker.is_alive():
            if self.worker.request_next(self.file_source):
                self.status.config(text="Останавливаю текущий файл. Журнал сохранится; готовое видео не создаётся.")
                self.next_file_button.config(state="disabled")

    def cuda_count_changed(self,*args):
        if self._cuda_count_changing:return
        self._cuda_count_changing=True
        try:self.apply_cuda_count()
        finally:self._cuda_count_changing=False

    def apply_cuda_count(self):
        try:count=int(self.cuda_count.get())
        except (ValueError,TypeError,self.tk.TclError):
            self.status.config(text="Укажи число потоков подачи от 1 до 8");return
        count=max(1,min(8,count));self.cuda_count.set(count)
        if self.worker and self.worker.is_alive():
            if not self.worker.set_cuda_workers(count):
                self.cuda_count.set(self.worker.worker_control.desired())
                self.status.config(text="Во время разбора число потоков можно увеличивать. Для уменьшения останови обработку.")
            else:self.status.config(text=f"Запрошено потоков подачи: {count}; новые запускаются без потери порядка кадров")
        else:self.status.config(text=f"При старте будет {count} потоков подачи")

    def toggle_pause(self):
        DIAG.event("UI_PAUSE",requested=not self.pause.is_set(),source=self.file_source)
        if self.pause.is_set():self.pause.clear();self.pause_button.config(text="Пауза")
        else:self.pause.set();self.pause_button.config(text="Продолжить")

    def draw_bar(self):
        self.fraction=self.progress_state.display_fraction
        w=max(1,self.bar.winfo_width());self.bar.delete("all")
        self.bar.create_rectangle(0,0,int(w*self.fraction),12,fill="#209c38",outline="")

    def draw_segment_bar(self):
        state=self.progress_state.segment
        w=max(1,self.segment_bar.winfo_width());left=6;right=max(left+1,w-6);limit=max(1,int(state["limit"]))
        seconds=max(0,min(state["limit"],state["seconds"]))
        key=(w,state["phase"],round(seconds,1),limit)
        if self.segment_draw_key==key:return
        self.segment_draw_key=key
        colors={"waiting":"#e4af18","joining":"#2589d7","present":"#209c38","idle":"#999999","closed":"#999999"}
        self.segment_bar.delete("all")
        self.segment_bar.create_rectangle(left,0,right,15,fill="#d2d2d2",outline="")
        self.segment_bar.create_rectangle(left,0,left+(right-left)*seconds/limit,15,fill=colors.get(state["phase"],"#999999"),outline="")
        for second in range(limit+1):
            x=left+(right-left)*second/limit
            self.segment_bar.create_line(x,16,x,24 if second%5==0 else 20,fill="#555555")
            self.segment_bar.create_text(x,33,text=str(second),fill="#444444",font=("Segoe UI",7),anchor="center")

    def refresh_progress(self):
        model=self.progress_state
        self.draw_bar();self.draw_segment_bar()
        if model.phase=='Восстановление журнала':
            text=f"Восстановление журнала {model.display_fraction:7.2%}   {model.done/1024**2:.1f}/{model.total/1024**2:.1f} МБ   Кадров: {model.restored_frames}   {model.rate/1024**2:.1f} МБ/с   ETA {duration(model.eta)}"
        else:
            text=f"Текущий файл {model.file_fraction:7.2%}   Файл {model.file_number}/{model.total_files}   {model.phase}   {model.done}/{model.total}   {model.rate:.2f} к/с   ETA этапа {duration(model.eta)}"
        self.progress_label.config(text=text)
        state=model.segment;elapsed=max(0,min(state["limit"],state["seconds"]))
        names={"waiting":"Накопление ожидания","joining":"Объединение промежутка","present":"Человек в кадре; ожидание сброшено","idle":"Ожидание следующего сегмента","closed":"Сброс; переход к следующему файлу"}
        self.segment_label.config(text=f"Сегмент {state['number']}   {names.get(state['phase'],state['phase'])}   {int(elapsed):02d} / {int(state['limit'])} с   Осталось {max(0,math.ceil(state['limit']-elapsed)):02d} с")
        self.segment_transition.config(text=state["transition"])

    def go_live(self):
        self.live=not self.live
        DIAG.event("UI_LIVE",enabled=self.live)
        if self.worker and self.worker.is_alive():
            if self.live:self.worker.preview_enabled.set()
            else:self.worker.preview_enabled.clear()
        self.live_button.config(text="Прямой эфир: "+("включён" if self.live else "выключен"))
        if self.live:
            self.history=self.latest_history
            if self.history:self.index=len(self.history)-1;self.current=self.history[-1]
        else:
            self.canvas.delete("all");self.image_bounds=None;self.photo=None
            self.verdict.config(text="Показ кадров выключен; анализ продолжается",fg="#333333")
            self.reason.config(text="")
        self.dirty=True

    def set_draw_mode(self,mode):
        if not self.live:self.go_live()
        self.draw_mode=mode;self.status.config(text="Нарисуй прямоугольник мышью: "+("проход/дверь, через которую человек уходит" if mode=="exits" else "статичное изображение или предмет"))

    def send_command(self,kind,value):
        if not self.file_source:
            self.status.config(text="Сначала запусти обработку файла")
            return
        if kind=="rules":
            try:save_rules(Path(self.file_source),value)
            except (OSError,ValueError) as error:
                self.status.config(text="Не удалось сохранить зоны: "+str(error));return
        self.commands.put((kind,value,self.file_source))

    def clear_regions(self):
        self.rules={"exits":[],"ignore":[]};self.send_command("rules",self.rules);self.dirty=True

    def normalized(self,x,y):
        if not self.image_bounds:return None
        left,top,w,h=self.image_bounds
        return max(0,min(1,(x-left)/w)),max(0,min(1,(y-top)/h))

    def begin_region(self,event):
        if self.draw_mode and self.image_bounds:self.drag_start=self.normalized(event.x,event.y)

    def move_region(self,event):
        if self.drag_start and self.image_bounds:
            left,top,w,h=self.image_bounds;x,y=self.drag_start
            self.canvas.delete("selection")
            self.canvas.create_rectangle(left+x*w,top+y*h,event.x,event.y,outline="#ffe000",width=2,tags="selection")

    def end_region(self,event):
        if not self.drag_start or not self.draw_mode:return
        end=self.normalized(event.x,event.y);start=self.drag_start
        box=[min(start[0],end[0]),min(start[1],end[1]),max(start[0],end[0]),max(start[1],end[1])]
        if area(box)>.0005:
            self.rules={key:list(value) for key,value in self.rules.items()};self.rules[self.draw_mode].append(box)
            self.send_command("rules",self.rules)
        self.draw_mode=self.drag_start=None;self.canvas.delete("selection");self.dirty=True

    def make_photo(self,image):
        ok,data=cv2.imencode(".png",image)
        return self.tk.PhotoImage(data=base64.b64encode(data.tobytes()).decode("ascii")) if ok else None

    def render(self):
        if not self.live or not self.current:return
        item=self.current
        image=cv2.imdecode(np.frombuffer(item["jpeg"],np.uint8),cv2.IMREAD_COLOR)
        w,h=max(1,self.canvas.winfo_width()),max(1,self.canvas.winfo_height())
        scale=min(w/image.shape[1],h/image.shape[0]);nw,nh=max(1,int(image.shape[1]*scale)),max(1,int(image.shape[0]*scale))
        display=cv2.resize(image,(nw,nh));self.photo=self.make_photo(display)
        left,top=(w-nw)//2,(h-nh)//2;self.image_bounds=(left,top,nw,nh)
        self.canvas.delete("all");self.canvas.create_image(left,top,anchor="nw",image=self.photo)
        color="#20d84b" if item["present"] else ("#dba000" if item.get("pending") else "#ed3737")
        self.canvas.create_rectangle(left+2,top+2,left+nw-2,top+nh-2,outline=color,width=5)
        for person in item["boxes"]:
            x1,y1,x2,y2=person["box"];c="#25ff60" if person["confirmed"] else "#ffcf30"
            self.canvas.create_rectangle(left+x1*nw,top+y1*nh,left+x2*nw,top+y2*nh,outline=c,width=2,dash=() if person["confirmed"] else (3,3))
            self.canvas.create_text(left+x1*nw+3,top+y1*nh+3,anchor="nw",fill=c,text=f"ID {person['id']}  {person['state']}",font=("Segoe UI",9))
        for kind,c in (("exits","#20cfff"),("ignore","#c790ff")):
            for x1,y1,x2,y2 in self.rules.get(kind,[]):self.canvas.create_rectangle(left+x1*nw,top+y1*nh,left+x2*nw,top+y2*nh,outline=c,width=2)
        maximum=max((d["confidence"] for d in item["detections"]),default=None)
        score = f"{maximum:.2f}" if maximum is not None else "нет рамки"
        self.verdict.config(text=f"Кадр {item['idx']+1}   {duration(item['time'])}   {'ЧЕЛОВЕК ЕСТЬ' if item['present'] else ('ОЖИДАНИЕ ВОЗВРАТА' if item.get('pending') else 'ЧЕЛОВЕКА НЕТ')}   YOLO {score}   {'Эфир' if self.live else 'История'}",fg=color)
        self.reason.config(text=item["reason"])

    def tick(self):
        try:
            ok,result=self.diagnostic_results.get_nowait()
            self.diagnostic_export_running=False;self.diagnostic_button.config(state="normal")
            self.status.config(text=("Диагностика сохранена: " if ok else "Ошибка диагностики: ")+result)
        except queue.Empty:pass
        for _ in range(24):
            try:event=self.events.get_nowait()
            except queue.Empty:break
            kind=event["kind"]
            if kind=="frame":
                self.progress_state.segment_event(event["frame"].get("segment",{}))
                self.refresh_progress()
                self.latest_history=event["history"]
                if self.live:
                    self.history=self.latest_history;self.index=len(self.history)-1;self.current=event["frame"];self.dirty=True
            elif kind=="source":
                self.next_file_button.config(state="normal")
                self.file_source=event["source"]
                self.rules=event["rules"];self.latest_history=[];self.history=[];self.current=None
                self.canvas.delete("all");self.image_bounds=None
                self.progress_state.source(event["number"],event["total"]);self.refresh_progress();self.verdict.config(text="Ожидание кадра..." if self.live else "Показ кадров выключен; анализ продолжается",fg="#333333");self.reason.config(text="")
                self.file_label.config(text=f"Файл {event['number']}/{event['total']}: {event['source']}")
            elif kind=="progress":
                self.progress_state.progress(event);self.refresh_progress()
            elif kind=="segment":
                self.progress_state.segment_event(event);self.refresh_progress()
            elif kind=="segment_work":
                self.progress_state.segment_work(event);self.refresh_progress()
            elif kind=="file_complete":
                self.next_file_button.config(state="disabled")
                self.progress_state.complete();self.refresh_progress()
            elif kind=="file_skipped":
                self.progress_state.complete();self.progress_state.phase="Отложен";self.refresh_progress()
                self.status.config(text=event["text"])
            elif kind=="cuda_workers":
                ready=event.get("ready");requested=event.get("requested",self.cuda_count.get())
                self.status.config(text=f"Потоки подачи: запрошено {requested}"+(f", работают {ready}" if ready is not None else "")+". YOLO выполняется одним GPU-потоком; порядок кадров сохраняется.")
            elif kind in ("status","error","done"):self.status.config(text=event["text"])
            elif kind=="cooler":self.cooler_label.config(text=event["text"])
            elif kind=="beep":quiet_beep()
            elif kind=="device":self.status.config(text="CUDA: "+event["text"])
            elif kind=="worker_finished":
                self.next_file_button.config(state="disabled")
                self.start_button.config(state="normal")
                self.choose_button.config(state="normal");self.folder_button.config(state="normal");self.cooler_check.config(state="normal")
        if self.dirty:self.render();self.dirty=False
        if self.closing:
            if not self.worker or not self.worker.is_alive():
                DIAG.lifecycle("GUI_DESTROY_AFTER_WORKER",origin=self.close_origin,source=self.file_source)
                self.root.destroy();return
        self.root.after(1,self.tick)

    def record_window_input(self,event):
        self.last_input={'at':time.time(),'widget':str(event.widget),'event_type':str(event.type),
                         'x':getattr(event,'x',None),'y':getattr(event,'y',None)}
        DIAG.event('UI_WINDOW_INPUT',**self.last_input)

    def root_destroyed(self,event):
        if event.widget is self.root:
            DIAG.lifecycle('TK_ROOT_DESTROY_EVENT',requested=self.closing,origin=self.close_origin,last_input=self.last_input)
            if not self.closing:
                LOG.error('UNEXPECTED_ROOT_DESTROY source=%s',self.file_source)
                self.stop.set();self.pause.clear()

    def close(self,origin='python-call'):
        DIAG.lifecycle('GUI_CLOSE_REQUEST',origin=origin,already_closing=self.closing,source=self.file_source,
                       worker_alive=bool(self.worker and self.worker.is_alive()),last_input=self.last_input)
        LOG.info("GUI close requested origin=%s",origin)
        self.close_origin=origin;self.closing=True;self.stop.set();self.pause.clear()
        self.status.config(text="Сохраняю состояние и завершаю текущую операцию...")

    def run(self):
        DIAG.lifecycle('MAINLOOP_ENTER')
        try:self.root.mainloop()
        finally:
            DIAG.lifecycle('MAINLOOP_RETURN',requested=self.closing,origin=self.close_origin,
                           worker_alive=bool(self.worker and self.worker.is_alive()),source=self.file_source)
            if not self.closing:
                LOG.error('UNEXPECTED_MAINLOOP_RETURN source=%s',self.file_source)
                self.stop.set();self.pause.clear()
            self.stop.set();self.pause.clear()
            if self.worker and self.worker.is_alive():self.worker.join()
            self.detector_service.close()


DIAG.instrument(globals())


if __name__=="__main__":
    try:
        diagnostic_stage("GUI initialization")
        Application().run()
        LOG.info("GUI mainloop returned")
    except BaseException:
        LOG.critical("APPLICATION EXITED WITH EXCEPTION",exc_info=True)
        raise
