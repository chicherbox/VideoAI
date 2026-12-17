"""Keep a process-exit log outside the GUI so native crashes remain observable."""
from __future__ import annotations
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import traceback
import time


def supervise(script=None,log_root=None,notify=False):
    script=Path(script or Path(__file__).with_name('filter_people.py')).resolve()
    root=Path(log_root or script.parent/'logs')
    folder=root/('launcher_'+datetime.now().strftime('%Y%m%d_%H%M%S')+'_'+str(os.getpid()))
    folder.mkdir(parents=True,exist_ok=True)
    log=folder/'supervisor.log';state={'launcher_pid':os.getpid(),'script':str(script),'python':sys.executable,'started_at':time.time()}
    def record(kind,**values):
        with log.open('a',encoding='utf-8') as out:
            out.write(datetime.now().isoformat(timespec='milliseconds')+' '+kind+' '+json.dumps(values,ensure_ascii=False,default=str)+'\n')
            out.flush();os.fsync(out.fileno())
    record('LAUNCHER_START',**state)
    try:
        with (folder/'child_output.log').open('ab',buffering=0) as output:
            command=[sys.executable,str(script)]
            record('SPAWN',command=command)
            child=subprocess.Popen(command,cwd=str(script.parent),stdout=output,stderr=output,
                                   creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            state['child_pid']=child.pid
            (folder/'process.json').write_text(json.dumps(state,indent=2),encoding='utf-8')
            record('CHILD_STARTED',pid=child.pid)
            code=child.wait()
        state.update(returncode=code,returncode_hex=f'0x{code & 0xffffffff:08X}',ended_at=time.time())
        record('CHILD_EXIT',**state)
        (folder/'process.json').write_text(json.dumps(state,indent=2),encoding='utf-8')
        if notify and code!=0 and os.name=='nt':
            import ctypes
            ctypes.windll.user32.MessageBoxW(None,'VideoAI завершилась с кодом '+state['returncode_hex']+'.\nДиагностика: '+str(folder),'VideoAI',0x10)
        return code
    except BaseException:
        record('LAUNCHER_ERROR',traceback=traceback.format_exc())
        raise

if __name__=='__main__':
    try:raise SystemExit(supervise(notify=True))
    except Exception:
        if os.name=='nt':
            import ctypes
            ctypes.windll.user32.MessageBoxW(None,'Не удалось запустить VideoAI. Смотри logs/launcher_.../supervisor.log.','VideoAI',0x10)
        raise
