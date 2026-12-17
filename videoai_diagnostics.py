"""Bounded asynchronous text diagnostics; standard library only, no video payloads."""
from __future__ import annotations
import contextvars
import functools
import hashlib
import inspect
import itertools
import json
import logging
import logging.handlers
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import time
import traceback
import zipfile

LOG=logging.getLogger('VideoAI')
FRAME_LOG=logging.getLogger('VideoAI.frames')
_CONTEXT=contextvars.ContextVar('videoai_call',default=None)
_IDS=itertools.count(1)
_MANAGER=None
DEEP_TRACE=threading.Event();DEEP_TRACE.set()
_LIFECYCLE_LOCK=threading.Lock()
_SECRET=re.compile(r'(?i)(password|passwd|secret|token|api[_-]?key|authorization)')

def summary(value,depth=0):
    if depth>6:return '<depth limit>'
    if value is None or isinstance(value,(bool,int,float)):return value
    if isinstance(value,Path):return str(value)
    if isinstance(value,str):
        if value.startswith('data:'):return '<data URL omitted>'
        return value[:2000]+('…' if len(value)>2000 else '')
    if isinstance(value,(bytes,bytearray,memoryview)):return {'type':type(value).__name__,'bytes':len(value)}
    shape=getattr(value,'shape',None)
    if shape is not None:return {'type':type(value).__name__,'shape':str(shape),'dtype':str(getattr(value,'dtype',''))}
    if isinstance(value,dict):
        return {str(k):('<redacted>' if _SECRET.search(str(k)) else summary(v,depth+1)) for k,v in list(value.items())[:50]}
    if isinstance(value,(list,tuple)):
        result=[summary(v,depth+1) for v in value[:20]]
        if len(value)>20:result.append({'omitted':len(value)-20})
        return result
    return '<'+type(value).__name__+'>'

def event(kind,**data):
    if not LOG.isEnabledFor(logging.DEBUG):return
    LOG.debug('%s %s',kind,json.dumps(summary(data),ensure_ascii=False,default=str))

def frame_event(kind,**data):
    if not FRAME_LOG.isEnabledFor(logging.DEBUG):return
    FRAME_LOG.debug('%s %s',kind,json.dumps(summary(data),ensure_ascii=False,default=str))

class DiagnosticHandler(logging.Handler):
    def __init__(self,manager):super().__init__();self.manager=manager
    def emit(self,record):
        # Render now: callers may reuse arrays/dicts after enqueueing. Never queue tensors.
        try:
            if record.levelno>=logging.ERROR:self.manager.errors=True
            target='frames' if record.name.endswith('.frames') else 'application'
            line=self.format(record)
            with self.manager.lock:
                self.manager.sequence+=1;number=self.manager.sequence
                try:self.manager.queue.put_nowait((target,line,number))
                except queue.Full:self.manager.dropped+=1
        except Exception:
            with self.manager.lock:self.manager.dropped+=1

class DiagnosticManager:
    def __init__(self,directory,capacity=20000):
        self.directory=Path(directory);self.directory.mkdir(parents=True,exist_ok=True)
        self.queue=queue.Queue(maxsize=capacity);self.lock=threading.Lock();self.sequence=0;self.dropped=0;self.errors=False
        self.stop=threading.Event();self.done=threading.Event();self.io_errors=0;self.rotations={};self.closed=False
        self.formatter=logging.Formatter('%(asctime)s.%(msecs)03d %(levelname)-8s [%(threadName)s:%(thread)d] %(message)s',datefmt='%Y-%m-%d %H:%M:%S')
        self.handler=DiagnosticHandler(self);self.handler.setFormatter(self.formatter)
        LOG.handlers.clear();LOG.addHandler(self.handler);LOG.setLevel(logging.DEBUG);LOG.propagate=False;LOG.disabled=False
        FRAME_LOG.handlers.clear();FRAME_LOG.propagate=True;FRAME_LOG.setLevel(logging.DEBUG)
        self.worker=threading.Thread(target=self._write,name='VideoAI-log-writer',daemon=True);self.worker.start()
        self.write_json('session.json',{'started_at':time.time(),'pid':os.getpid(),'text_logs':True,'queue_capacity':capacity,
            'rotation_bytes':{'application':20*1024**2,'frames':32*1024**2},'backups_per_stream':6,
            'raw_images_audio_and_base64':'not included','status':'running'})
    def write_json(self,name,data):
        p=self.directory/name;temp=p.with_suffix('.tmp')
        temp.write_text(json.dumps(data,ensure_ascii=False,indent=2,default=str),encoding='utf-8');os.replace(temp,p)
    def _write(self):
        streams={};sizes={};reported=0;last_flush=time.monotonic()
        try:
            for name in ('application','frames'):
                p=self.directory/(name+'.log');streams[name]=p.open('a',encoding='utf-8');sizes[name]=p.stat().st_size
            while not self.stop.is_set() or not self.queue.empty():
                try:target,line,number=self.queue.get(timeout=.1)
                except queue.Empty:
                    for stream in streams.values():stream.flush()
                    continue
                try:
                    text=f'seq={number} {line}\n';size=len(text.encode('utf-8'))
                    limit=(32 if target=='frames' else 20)*1024**2
                    if sizes[target]+size>limit:
                        streams[target].close();base=self.directory/(target+'.log')
                        for n in range(6,0,-1):
                            dst=Path(str(base)+'.'+str(n));src=base if n==1 else Path(str(base)+'.'+str(n-1))
                            if n==6:dst.unlink(missing_ok=True)
                            if src.exists():os.replace(src,dst)
                        streams[target]=base.open('a',encoding='utf-8');sizes[target]=0
                        self.rotations[target]=self.rotations.get(target,0)+1
                    streams[target].write(text);sizes[target]+=size
                    if self.dropped!=reported:
                        streams['application'].write(f'LOG_OVERFLOW total_dropped={self.dropped}; some trace records were lost\n');reported=self.dropped
                    if time.monotonic()-last_flush>=.5:
                        for stream in streams.values():stream.flush()
                        last_flush=time.monotonic()
                except Exception:
                    self.io_errors+=1
                finally:self.queue.task_done()
        except Exception:
            self.io_errors+=1
            try:(self.directory/'logging_failure.txt').write_text(traceback.format_exc(),encoding='utf-8')
            except OSError:pass
        finally:
            for stream in streams.values():
                try:stream.flush();stream.close()
                except OSError:pass
            self.done.set()
    def stats(self):
        return {'queued':self.queue.qsize(),'records':self.sequence,'dropped':self.dropped,'io_errors':self.io_errors,
                'rotations':dict(self.rotations),'writer_alive':self.worker.is_alive()}
    def flush(self,timeout=5):
        deadline=time.monotonic()+timeout
        while self.queue.unfinished_tasks and self.worker.is_alive() and time.monotonic()<deadline:time.sleep(.01)
        return self.queue.unfinished_tasks==0
    def close(self):
        if self.closed:return
        self.closed=True
        event('DIAGNOSTICS_CLOSE',**self.stats());self.stop.set();self.worker.join(timeout=10)
        self.write_json('logging_summary.json',{**self.stats(),'ended_at':time.time(),'drained':not self.queue.unfinished_tasks})
        LOG.removeHandler(self.handler)
    def export(self,destination):
        event('DIAGNOSTICS_EXPORT_BEGIN',destination=str(destination));self.flush()
        return export_archive(self.directory.parent,destination,self.directory)

def start(directory,capacity=20000):
    global _MANAGER
    _MANAGER=DiagnosticManager(directory,capacity);return _MANAGER

def trace(function,deep=False):
    @functools.wraps(function)
    def wrapped(*args,**kwargs):
        if not LOG.isEnabledFor(logging.DEBUG) or (deep and not DEEP_TRACE.is_set()):return function(*args,**kwargs)
        call=next(_IDS);parent=_CONTEXT.get();token=_CONTEXT.set(call);clock=time.perf_counter()
        event('CALL_BEGIN',call=call,parent=parent,function=function.__qualname__,args=args,kwargs=kwargs)
        try:
            value=function(*args,**kwargs)
            event('CALL_END',call=call,function=function.__qualname__,elapsed_ms=round((time.perf_counter()-clock)*1000,3),result=value)
            return value
        except BaseException as error:
            if type(error).__name__ in ('Stopped','NextFile','GeneratorExit','SystemExit'):
                event('CALL_CANCEL',call=call,function=function.__qualname__,reason=type(error).__name__)
            else:LOG.exception('CALL_ERROR call=%s function=%s elapsed_ms=%.3f',call,function.__qualname__,(time.perf_counter()-clock)*1000)
            raise
        finally:_CONTEXT.reset(token)
    return wrapped

def instrument(namespace):
    # Control/processing boundaries are traced; image bytes, Tk redraw loops and tensor internals are excluded.
    methods={
      'Application':'choose_file choose_folder start next_file apply_cuda_count toggle_pause go_live set_draw_mode send_command clear_regions begin_region end_region request_stop close',
      'Analyzer':'request_next set_cuda_workers apply_commands run process',
      'CudaDetector':'__init__ detect_batch _detect_batch',
      'FrameStore':'__init__ _replay video migrate_legacy record finish_analysis exclude_frame export_csv mark_complete flush close',
      'VideoAssembler':'assemble probe wait_process',
      'PartWriter':'__init__ write finish abort',
      'CoolerBoostController':'call enable restore',
      'FramePipeline':'__enter__ __exit__ infer decode fail',
    }
    for cls,names in methods.items():
        for name in names.split():
            target=namespace[cls]
            if hasattr(target,name):setattr(target,name,trace(getattr(target,name)))
    detail={
      'Application':'gui_exception export_diagnostics make_photo render normalized move_region',
      'Analyzer':'checkpoint preview',
      'AutomaticPresence':'update restore snapshot present pending progress reason',
      'FrameStore':'get set last _append _apply_frame ranges',
      'CudaWorkerControl':'increase',
      'FramePipeline':'put report ensure_workers',
    }
    for cls,names in detail.items():
        for name in names.split():
            target=namespace[cls]
            if hasattr(target,name):setattr(target,name,trace(getattr(target,name),deep=True))
    for name in ('collect_sources','read_rules','save_rules','open_capture','encoder_args','atomic_json','quiet_beep'):
        namespace[name]=trace(namespace[name])

def set_deep_trace(enabled):
    if enabled:DEEP_TRACE.set()
    else:DEEP_TRACE.clear()
    lifecycle('TRACE_MODE',enabled=bool(enabled))


def lifecycle(kind,**values):
    """Low-frequency exit evidence bypasses the asynchronous queue and fsyncs."""
    data={'time':time.time(),'pid':os.getpid(),'thread':threading.current_thread().name,
          'event':kind,**summary(values),'python_stack':traceback.format_stack(limit=25)}
    event('LIFECYCLE',**data)
    if _MANAGER is None:return
    try:
        with _LIFECYCLE_LOCK,(_MANAGER.directory/'lifecycle.log').open('a',encoding='utf-8') as out:
            out.write(json.dumps(data,ensure_ascii=False,default=str)+'\n');out.flush();os.fsync(out.fileno())
    except OSError:LOG.exception('Cannot persist lifecycle evidence')


def watch_tk(root):
    original_destroy=root.destroy;original_quit=root.quit
    def destroy():
        lifecycle('TK_ROOT_DESTROY_CALL')
        return original_destroy()
    def quit_mainloop():
        lifecycle('TK_MAINLOOP_QUIT_CALL')
        return original_quit()
    root.destroy=destroy;root.quit=quit_mainloop
    def tcl_destroy(command,operation):
        words=root.tk.splitlist(command)
        if '.' in words[1:]:lifecycle('TCL_ROOT_DESTROY',command=command,operation=operation)
    name=root.register(tcl_destroy)
    root.tk.call('trace','add','execution','destroy','enter',name)
    lifecycle('TK_WATCH_INSTALLED')


def command_summary(command):
    if not isinstance(command,(list,tuple)):return summary(command)
    result=[];hide=False
    for value in command:
        text=str(value)
        if hide:result.append('<redacted>');hide=False;continue
        result.append(re.sub(r'(?i)(token|password|secret|api_key)=\S+',r'\1=<redacted>',text))
        if text.startswith('-') and _SECRET.search(text):hide=True
    return result

def run_process(command,*args,**kwargs):
    clock=time.perf_counter();event('PROCESS_RUN',command=command_summary(command),timeout=kwargs.get('timeout'))
    try:
        result=subprocess.run(command,*args,**kwargs)
        event('PROCESS_RESULT',command=command_summary(command),returncode=result.returncode,elapsed_ms=round((time.perf_counter()-clock)*1000,3),stdout=result.stdout,stderr=result.stderr)
        return result
    except BaseException:LOG.exception('PROCESS_RUN_ERROR command=%s',command_summary(command));raise

class LoggedProcess:
    def __init__(self,command,*args,**kwargs):
        self.clock=time.perf_counter();self.reported=False;self.command=command_summary(command)
        event('PROCESS_SPAWN',command=self.command)
        try:self.process=subprocess.Popen(command,*args,**kwargs)
        except BaseException:LOG.exception('PROCESS_SPAWN_ERROR command=%s',self.command);raise
        event('PROCESS_STARTED',pid=self.process.pid,command=self.command)
    def __getattr__(self,name):return getattr(self.process,name)
    def _report(self,code):
        if code is not None and not self.reported:
            self.reported=True;event('PROCESS_EXIT',pid=self.process.pid,returncode=code,elapsed_ms=round((time.perf_counter()-self.clock)*1000,3),command=self.command)
        return code
    def poll(self):return self._report(self.process.poll())
    def wait(self,*args,**kwargs):return self._report(self.process.wait(*args,**kwargs))
    def terminate(self):event('PROCESS_TERMINATE',pid=self.process.pid);return self.process.terminate()
    def kill(self):event('PROCESS_KILL',pid=self.process.pid);return self.process.kill()

def export_archive(log_root,destination,current=None):
    root=Path(log_root);destination=Path(destination);destination.parent.mkdir(parents=True,exist_ok=True)
    sessions=sorted((p for p in root.iterdir() if p.is_dir()),key=lambda p:p.stat().st_mtime,reverse=True)[:3]
    if current and Path(current) not in sessions:sessions.insert(0,Path(current))
    # A restart creates two fresh directories. Still include the previous GUI's
    # matching observer, even if its folder is older than the last-three cutoff.
    pids=set()
    for folder in list(sessions):
        try:pids.add(json.loads((folder/'session.json').read_text(encoding='utf-8'))['pid'])
        except (OSError,ValueError,KeyError):pass
    for state in root.glob('launcher_*/process.json'):
        try:
            if json.loads(state.read_text(encoding='utf-8')).get('child_pid') in pids and state.parent not in sessions:sessions.append(state.parent)
        except (OSError,ValueError):pass

    temp=destination.with_suffix(destination.suffix+'.tmp');skipped=[];included=[]
    try:
        with zipfile.ZipFile(temp,'w',zipfile.ZIP_DEFLATED,compresslevel=3) as archive:
            for folder in sessions:
                for path in sorted(folder.rglob('*')):
                    if not path.is_file() or path==temp or path==destination:continue
                    # Never export footage, source journals, SQLite, weights or screenshots.
                    if path.suffix.lower() not in ('.log','.txt','.json') and not re.search(r'\.log\.\d+$',path.name):continue
                    try:
                        size=path.stat().st_size
                        with path.open('rb') as src,archive.open(path.relative_to(root).as_posix(),'w') as dst:
                            remaining=size
                            while remaining:
                                chunk=src.read(min(1024*1024,remaining))
                                if not chunk:break
                                dst.write(chunk);remaining-=len(chunk)
                        included.append({'path':path.relative_to(root).as_posix(),'bytes':size-remaining})
                    except OSError as error:skipped.append({'path':str(path),'error':str(error)})
            archive.writestr('diagnostic_manifest.json',json.dumps({'created_at':time.time(),'snapshot_while_running':True,'included':included,'skipped':skipped,
                'note':'Logs may contain file paths and detections. No images, video, audio, model weights or source analysis journals are included.'},ensure_ascii=False,indent=2))
        os.replace(temp,destination)
    finally:temp.unlink(missing_ok=True)
    return str(destination)

_INSTANCE_HANDLE=None

def claim_instance(script):
    """One GUI per installed script; do not hold the lock in a Python relaunch parent."""
    global _INSTANCE_HANDLE
    if os.name!='nt':return True
    import atexit
    import ctypes
    from ctypes import wintypes
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.CreateMutexW.argtypes=[wintypes.LPVOID,wintypes.BOOL,wintypes.LPCWSTR]
    kernel.CreateMutexW.restype=wintypes.HANDLE
    kernel.CloseHandle.argtypes=[wintypes.HANDLE];kernel.CloseHandle.restype=wintypes.BOOL
    name='Local\\VideoAI.GUI.'+hashlib.sha256(str(Path(script).resolve()).casefold().encode('utf-8')).hexdigest()[:24]
    handle=kernel.CreateMutexW(None,False,name);exists=ctypes.get_last_error()==183
    if not handle:raise ctypes.WinError(ctypes.get_last_error())
    if exists:
        kernel.CloseHandle(handle);event('DUPLICATE_INSTANCE',script=str(script),mutex=name)
        user=ctypes.WinDLL('user32',use_last_error=True)
        user.FindWindowW.argtypes=[wintypes.LPCWSTR,wintypes.LPCWSTR];user.FindWindowW.restype=wintypes.HWND
        user.ShowWindow.argtypes=[wintypes.HWND,ctypes.c_int];user.SetForegroundWindow.argtypes=[wintypes.HWND]
        window=user.FindWindowW(None,'VideoAI — автоматические сегменты')
        if window:user.ShowWindow(window,9);user.SetForegroundWindow(window)
        else:
            user.MessageBoxW.argtypes=[wintypes.HWND,wintypes.LPCWSTR,wintypes.LPCWSTR,ctypes.c_uint]
            user.MessageBoxW(None,'VideoAI уже запущен. Используй открытое окно приложения.','VideoAI',0x40)
        return False
    _INSTANCE_HANDLE=handle
    atexit.register(lambda:kernel.CloseHandle(handle))
    event('INSTANCE_LOCK_ACQUIRED',mutex=name)
    return True
