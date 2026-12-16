"""Optional native-resolution TensorRT FP16 export, with a visible status window."""
import os,sys,json,shutil,subprocess,threading,queue,traceback
from pathlib import Path
import tkinter as tk
from tkinter import filedialog,messagebox,ttk

ROOT=Path(r'D:\VideoAI')
WEIGHTS=ROOT/'models'/'yolo11n.pt'

def export(source):
    import cv2,torch
    from ultralytics import YOLO
    from ultralytics.cfg import DEFAULT_CFG_DICT
    # No package auto-installation during a potentially lengthy engine build.
    import tensorrt
    import ultralytics.utils.checks as checks
    checks.AUTOINSTALL=False
    if not torch.cuda.is_available():raise RuntimeError('CUDA PyTorch is required')
    cap=cv2.VideoCapture(source)
    try:
        ok,frame=cap.read()
        if not ok:raise RuntimeError('Cannot read selected video')
        h,w=frame.shape[:2];h=(h+31)//32*32;w=(w+31)//32*32
    finally:cap.release()
    if not WEIGHTS.is_file():raise RuntimeError('First start VideoAI to download models/yolo11n.pt')
    folder=ROOT/'engines'/f'{w}x{h}';folder.mkdir(parents=True,exist_ok=True)
    local=folder/'yolo11n.pt';shutil.copy2(WEIGHTS,local)
    marker=folder/'yolo11n.json';marker.unlink(missing_ok=True)
    precision={'quantize':16} if 'quantize' in DEFAULT_CFG_DICT else {'half':True}
    result=YOLO(str(local)).export(format='engine',device=0,imgsz=(h,w),batch=2,dynamic=False,workspace=1,**precision)
    metadata={'gpu':torch.cuda.get_device_name(0),'weights_size':WEIGHTS.stat().st_size,
              'weights_mtime_ns':WEIGHTS.stat().st_mtime_ns,'size':[h,w],'batch':2,'tensorrt':tensorrt.__version__}
    marker.write_text(json.dumps(metadata),encoding='utf-8')
    print('Ready:',result,flush=True)

if '--worker' in sys.argv:
    try:export(sys.argv[sys.argv.index('--worker')+1])
    except Exception:traceback.print_exc();raise SystemExit(1)
else:
    root=tk.Tk();root.title('VideoAI — TensorRT FP16');root.geometry('660x210')
    text=tk.StringVar(value='Выбери пример видео. Будет создан движок под его полное разрешение.\nПеред сборкой останови анализ VideoAI, чтобы освободить видеопамять.')
    ttk.Label(root,textvariable=text,wraplength=630).pack(padx=15,pady=15)
    events=queue.Queue();running=False
    bar=ttk.Progressbar(root,mode='indeterminate');bar.pack(fill='x',padx=15)
    def choose():
        global running
        source=filedialog.askopenfilename(parent=root,filetypes=[('MP4','*.mp4')])
        if not source:return
        running=True;button.config(state='disabled');bar.start()
        text.set('Собирается TensorRT FP16. Это может занять несколько минут.\nПодробности: D:\\VideoAI\\logs\\tensorrt_build.log')
        def work():
            try:
                (ROOT/'logs').mkdir(parents=True,exist_ok=True)
                with (ROOT/'logs'/'tensorrt_build.log').open('w',encoding='utf-8') as log:
                    code=subprocess.call([sys.executable,str(Path(__file__).resolve()),'--worker',source],stdout=log,stderr=log,
                                         creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                events.put(code)
            except Exception:
                events.put(str(traceback.format_exc()))
        threading.Thread(target=work,daemon=False).start()
    button=ttk.Button(root,text='Выбрать MP4 и собрать TensorRT',command=choose);button.pack(pady=12)
    def tick():
        global running
        try:result=events.get_nowait()
        except queue.Empty:root.after(200,tick);return
        running=False;bar.stop();button.config(state='normal')
        text.set('Готово. VideoAI автоматически использует движок для этого разрешения.' if result==0 else
                 'Сборка не выполнена. VideoAI продолжит работать через PyTorch.\nСмотри D:\\VideoAI\\logs\\tensorrt_build.log. Нужны совместимые TensorRT и Python.')
        root.after(200,tick)
    def close():
        if running:messagebox.showinfo('VideoAI','Дождись завершения сборки.');return
        root.destroy()
    root.protocol('WM_DELETE_WINDOW',close);root.after(200,tick);root.mainloop()
