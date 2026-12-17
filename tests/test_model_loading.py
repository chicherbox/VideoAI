"""Native detector creation, prediction and cleanup stay in one owner thread."""
import importlib.util
from pathlib import Path
import sys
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
    def test_one_model_and_all_native_calls_in_same_thread(self):
        created=[];calls=[];destroyed=[];errors=[];results={}
        class Detector:
            max_batch=2
            def __init__(self,settings):created.append(threading.get_ident())
            def detect_batch(self,frames):
                calls.append(threading.get_ident());return [[value] for value in frames]
            def __del__(self):destroyed.append(threading.get_ident())
        with patch.object(m,'CudaDetector',Detector):
            factory=m.CudaDetectorFactory(m.Settings())
            def predict(lane):
                try:results[lane]=factory(lane).detect_batch([lane,lane+10])
                except BaseException as error:errors.append(error)
            threads=[threading.Thread(target=predict,args=(i,)) for i in range(4)]
            try:
                for thread in threads:thread.start()
                for thread in threads:thread.join(5);self.assertFalse(thread.is_alive())
            finally:factory.close()
        self.assertFalse(errors);self.assertEqual(len(created),1);self.assertEqual(len(calls),4)
        self.assertEqual(set(created+calls+destroyed),{factory.owner.thread.ident})
        self.assertNotEqual(created[0],threading.get_ident())
        for lane in range(4):self.assertEqual(results[lane],[[lane],[lane+10]])

    def test_startup_error_and_prediction_error_are_forwarded(self):
        def failed():raise ValueError('load failed')
        with self.assertRaisesRegex(ValueError,'load failed'):m.GPUInferenceOwner(failed)
        class Detector:
            def detect_batch(self,frames):raise RuntimeError('predict failed')
        owner=m.GPUInferenceOwner(Detector)
        try:
            with self.assertRaisesRegex(RuntimeError,'predict failed'):owner.predict([1])
        finally:owner.close()
        with self.assertRaisesRegex(RuntimeError,'остановлен'):owner.predict([2])

if __name__=='__main__':unittest.main()
