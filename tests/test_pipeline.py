import sys,types,importlib.util,tempfile,threading,time,queue,sqlite3
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
cv=types.ModuleType('cv2');cv.setNumThreads=lambda n:None;cv.CAP_PROP_POS_FRAMES=1
sys.modules['cv2']=cv;sys.modules['numpy']=types.ModuleType('numpy')
spec=importlib.util.spec_from_file_location('videoai',Path(__file__).resolve().parents[1]/'filter_people.py');m=importlib.util.module_from_spec(spec);sys.modules['videoai']=m;spec.loader.exec_module(m)
class Cap:
 def __init__(self,start=0):self.n=start
 def read(self):
  n=self.n;self.n+=1;return (n%17!=0,n)
 def set(self,prop,n):self.n=n;return True
class Detector:
 max_batch=2
 def detect_batch(self,frames):
  time.sleep(.002)
  return [[f] for f in frames]
for start,count in [(0,101),(13,119),(0,3),(0,0)]:
 control=m.CudaWorkerControl(4)
 with m.FramePipeline(Cap(start),start,count,lambda lane:Detector(),lambda:None,control) as pipe:
  got=[]
  for idx,frame,detections in pipe:
   got.append(idx)
   assert detections==([idx] if idx%17 else [])
   if idx==30:control.increase(6)
  assert got==list(range(start,count))
print('PASS batched pipeline order, unreadable frames, odd resume, dynamic worker addition, EOF')
with tempfile.TemporaryDirectory() as d:
 root=Path(d);m.INPUT=root;m.WORK=root/'cache';m.WEIGHTS=root/'model.pt';m.WEIGHTS.touch()
 source=root/'camera.mp4';source.write_bytes(b'input');settings=m.Settings();store=m.FrameStore(source,settings);store.video(1,80);logic=m.AutomaticPresence(settings,{},1)
 for idx in range(80):
  detections=[m.Detection((0,0,.5,.5),.9)] if idx in [0,12,79] else []
  gap=logic.update(idx,detections);store.record(idx,detections,logic,True,gap)
 store.flush();assert store.last()==79;store.close()
 store=m.FrameStore(source,settings);assert store.last()==79;assert store.get('logic')['idx']==79
 store.finish_analysis(80);store.close()
 store=m.FrameStore(source,settings);assert store.get('analysis_complete');store.close()
 print('PASS grouped SQLite writes, gap restoration, journal replay and complete marker')
# Disabled preview must never access or encode frame data.
a=m.Analyzer(queue.Queue(),queue.Queue(),threading.Event(),threading.Event(),m.Settings())
a.preview_enabled.clear();a.preview(object(),0,25,None,[])
a.preview_enabled.set();a.last_preview=time.monotonic();a.preview(object(),0,25,None,[])
print('PASS preview off and rate limit skip image processing')
# OOM splitting retries every frame without changing order.
class OOM(Exception):pass
class Context:
 def __enter__(self):return self
 def __exit__(self,*args):pass
d=m.CudaDetector.__new__(m.CudaDetector);d.max_batch=4;d.stream=None
d.torch=types.SimpleNamespace(cuda=types.SimpleNamespace(OutOfMemoryError=OOM,stream=lambda s:Context()),inference_mode=lambda:Context())
def infer(frames):
 if len(frames)>1:raise OOM()
 return [[frames[0]]]
d._detect_batch=infer
assert d.detect_batch([1,2,3,4])==[[1],[2],[3],[4]] and d.max_batch==1
print('PASS adaptive OOM batch reduction')
