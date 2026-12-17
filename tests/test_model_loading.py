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
        created=[];calls=[];batches=[];destroyed=[];errors=[];results={}
        class Detector:
            max_batch=2
            def __init__(self,settings):created.append(threading.get_ident())
            def detect_batch(self,frames):
                calls.append(threading.get_ident());batches.append(len(frames));return [[value] for value in frames]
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
        self.assertFalse(errors);self.assertEqual(len(created),1);self.assertEqual(sum(batches),8)
        self.assertEqual(set(created+calls+destroyed),{factory.owner.thread.ident})
        self.assertNotEqual(created[0],threading.get_ident())
        for lane in range(4):self.assertEqual(results[lane],[[lane],[lane+10]])

    def test_stop_start_reuses_model_and_owner(self):
        created=[]
        class Detector:
            max_batch=4
            def __init__(self,settings):created.append(threading.get_ident())
            def detect_batch(self,frames):return [[x] for x in frames]
        with patch.object(m,'CudaDetector',Detector):
            service=m.DetectorService()
            try:
                first=service.acquire(m.Settings());owner=first.owner.thread.ident
                self.assertEqual(first(0).detect_batch([1]),[[1]])
                second=service.acquire(m.Settings())
                self.assertIs(first,second);self.assertEqual(second.owner.thread.ident,owner)
                self.assertEqual(second(0).detect_batch([2]),[[2]])
                self.assertEqual(len(created),1)
            finally:service.close()
            self.assertFalse(first.owner.thread.is_alive())

    def test_owner_merges_pending_requests_and_drains_before_close(self):
        entered=threading.Event();release=threading.Event();batches=[]
        class Detector:
            max_batch=4
            def detect_batch(self,frames):
                batches.append(list(frames))
                if frames==[-1]:entered.set();release.wait(5)
                return [[x] for x in frames]
        owner=m.GPUInferenceOwner(Detector,max_batch=4)
        first=m.queue.Queue();owner.tasks.put(([-1],first));self.assertTrue(entered.wait(5))
        replies=[m.queue.Queue() for _ in range(4)]
        for index,response in enumerate(replies):owner.tasks.put(([index],response))
        closer=threading.Thread(target=owner.close);closer.start();release.set();closer.join(5)
        self.assertFalse(closer.is_alive());self.assertEqual(batches,[[-1],[0,1,2,3]])
        for index,response in enumerate(replies):self.assertEqual(response.get(timeout=1),(True,[[index]]))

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
