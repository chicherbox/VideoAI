"""Model copies must not re-read torch checkpoints or overlap active inference."""
import importlib.util
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
cv=types.ModuleType('cv2');cv.setNumThreads=lambda n:None
sys.modules['cv2']=cv;sys.modules['numpy']=types.ModuleType('numpy')
spec=importlib.util.spec_from_file_location('model_app',Path(__file__).resolve().parents[1]/'filter_people.py')
m=importlib.util.module_from_spec(spec);sys.modules[spec.name]=m;spec.loader.exec_module(m)

class LoadingTests(unittest.TestCase):
    def test_one_checkpoint_load_private_models_and_exclusive_creation(self):
        gate=m.ModelActivityGate();loaded=[];copies=[];detectors=[];errors=[]
        class Model:
            def __init__(self,path):
                self.values=[1,2,3];loaded.append(path)
                assert gate.writer and not gate.readers
            def to(self,device):return self
            def __deepcopy__(self,memo):
                assert gate.writer and not gate.readers
                clone=object.__new__(Model);clone.values=list(self.values);copies.append(clone);return clone
        class Detector:
            def __init__(self,settings,model=None):
                assert gate.writer and not gate.readers
                self.model=model;detectors.append(self)
        fake_torch=types.ModuleType('torch');fake_torch.cuda=types.SimpleNamespace(synchronize=lambda:None)
        fake_ultra=types.ModuleType('ultralytics');fake_ultra.YOLO=Model
        with tempfile.TemporaryDirectory() as temp,patch.dict(sys.modules,{'torch':fake_torch,'ultralytics':fake_ultra}),patch.object(m,'_MODEL_ACTIVITY',gate),patch.object(m,'CudaDetector',Detector),patch.object(m,'WEIGHTS',Path(temp)/'yolo11n.pt'):
            factory=m.CudaDetectorFactory(m.Settings())
            active=threading.Event();release=threading.Event();started=threading.Event()
            def predict():
                with gate.inference():active.set();release.wait(5)
            reader=threading.Thread(target=predict);reader.start();self.assertTrue(active.wait(3))
            def construct():
                started.set()
                try:factory(0)
                except BaseException as error:errors.append(error)
            writer=threading.Thread(target=construct);writer.start();self.assertTrue(started.wait(3))
            self.assertEqual(len(copies),0)
            release.set();reader.join(3);writer.join(3)
            self.assertFalse(reader.is_alive());self.assertFalse(writer.is_alive());self.assertFalse(errors)
            threads=[threading.Thread(target=lambda lane=lane:factory(lane)) for lane in range(1,4)]
            for thread in threads:thread.start()
            for thread in threads:thread.join(3);self.assertFalse(thread.is_alive())
            self.assertEqual(len(loaded),1);self.assertEqual(len(copies),4)
            self.assertEqual(len({id(detector.model) for detector in detectors}),4)
            copies[0].values.append(9);self.assertEqual(factory.cpu_template.values,[1,2,3])
            for other in copies[1:]:self.assertEqual(other.values,[1,2,3])

    def test_mutation_exception_releases_gate(self):
        gate=m.ModelActivityGate()
        with self.assertRaises(ValueError):
            with gate.mutation():raise ValueError('failed load')
        with gate.inference():self.assertEqual(gate.readers,1)
        self.assertEqual(gate.readers,0);self.assertFalse(gate.writer)

if __name__=='__main__':unittest.main()
