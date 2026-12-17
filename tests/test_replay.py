"""Resume journal replay must report progress and respond to stop before CUDA."""
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
cv=types.ModuleType('cv2');cv.setNumThreads=lambda count:None
sys.modules['cv2']=cv;sys.modules['numpy']=types.ModuleType('numpy')
spec=importlib.util.spec_from_file_location('replay_app',Path(__file__).resolve().parents[1]/'filter_people.py')
m=importlib.util.module_from_spec(spec);sys.modules[spec.name]=m;spec.loader.exec_module(m)

class ReplayTests(unittest.TestCase):
    def fixture(self,root,count=1800):
        m.INPUT=root;m.WORK=root/'cache';m.WEIGHTS=root/'weights.pt';m.WEIGHTS.touch()
        source=root/'source.mp4';source.write_bytes(b'original')
        store=m.FrameStore(source,m.Settings());store.video(25,3000);store.close()
        journal=source.with_suffix('.log')
        with journal.open('ab') as out:
            for idx in range(count):
                row={'type':'frame','idx':idx,'raw':0,'present':0,'valid':1,'reason':'empty','boxes':[],
                     'logic':{'idx':idx,'active':False,'found':False,'last_seen':None},'fill_gap':None}
                out.write((json.dumps(row)+'\n').encode())
        return source,journal

    def test_progress_and_analysis_progress_are_independent(self):
        with tempfile.TemporaryDirectory() as temp:
            source,journal=self.fixture(Path(temp));events=[];calls=[]
            original=journal.read_bytes()
            store=m.FrameStore(source,m.Settings(),lambda:calls.append(True),lambda kind,**data:events.append((kind,data)))
            try:self.assertEqual(store.last(),1799)
            finally:store.close()
            self.assertEqual(journal.read_bytes(),original)
            self.assertGreaterEqual(len(calls),8)
            progress=[data for kind,data in events if kind=='progress']
            self.assertEqual(progress[0]['done'],0)
            self.assertEqual(progress[-1]['done'],len(original))
            self.assertEqual(progress[-1]['frames'],1800)
            state=m.ProgressState();state.source(1,2);state.progress(progress[-1])
            self.assertEqual(state.display_fraction,1);self.assertEqual(state.file_fraction,0)
            state.progress({'phase':'Анализ и запись','done':1800,'total':3000,'rate':10,'eta':120})
            self.assertAlmostEqual(state.display_fraction,.48)

    def test_stop_during_replay_preserves_journal_and_can_resume(self):
        with tempfile.TemporaryDirectory() as temp:
            source,journal=self.fixture(Path(temp));original=journal.read_bytes();calls=0
            def stop():
                nonlocal calls
                calls+=1
                if calls==4:raise m.Stopped()
            with self.assertRaises(m.Stopped):m.FrameStore(source,m.Settings(),stop)
            self.assertEqual(journal.read_bytes(),original)
            store=m.FrameStore(source,m.Settings())
            try:self.assertEqual(store.last(),1799)
            finally:store.close()

    def test_truncated_final_line_is_the_only_removed_data(self):
        with tempfile.TemporaryDirectory() as temp:
            source,journal=self.fixture(Path(temp),count=10);valid=journal.read_bytes()
            with journal.open('ab') as handle:handle.write(b'{"type":"frame"')
            store=m.FrameStore(source,m.Settings())
            try:self.assertEqual(store.last(),9)
            finally:store.close()
            self.assertEqual(journal.read_bytes(),valid)

if __name__=='__main__':unittest.main()
