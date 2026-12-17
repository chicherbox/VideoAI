"""Diagnostic output and process tracing; no GPU or video dependencies required."""
import json
import logging
from pathlib import Path
import queue
import sys
import tempfile
import unittest
import zipfile
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import videoai_diagnostics as diag

class DiagnosticsTests(unittest.TestCase):
    def test_trace_exceptions_frames_and_export(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);directory=root/'logs'/'session'
            manager=diag.start(directory)
            try:
                @diag.trace
                def action(password=None):raise ValueError('synthetic failure')
                with self.assertRaises(ValueError):action(password='not-for-log')
                diag.frame_event('FRAME_DECISION',idx=12,boxes=[{'box':[.1,.2,.3,.4],'confidence':.9}],jpeg=b'IMAGE_CONTENT')
                self.assertTrue(manager.flush())
                output=manager.export(root/'diagnostics.zip')
            finally:manager.close()
            application=(directory/'application.log').read_text(encoding='utf-8')
            frames=(directory/'frames.log').read_text(encoding='utf-8')
            self.assertIn('CALL_BEGIN',application);self.assertIn('CALL_ERROR',application)
            self.assertIn('ValueError: synthetic failure',application)
            self.assertNotIn('not-for-log',application)
            self.assertIn('0.4',frames);self.assertNotIn('IMAGE_CONTENT',frames)
            with zipfile.ZipFile(output) as archive:
                self.assertIn('session/application.log',archive.namelist())
                self.assertIn('session/frames.log',archive.namelist())
                self.assertIn('diagnostic_manifest.json',archive.namelist())
            self.assertTrue((directory/'application.log').exists())
            self.assertTrue(json.loads((directory/'logging_summary.json').read_text())['drained'])

    def test_process_exit_stdout_stderr(self):
        with tempfile.TemporaryDirectory() as temp:
            manager=diag.start(temp)
            try:
                result=diag.run_process([sys.executable,'-c',"import sys;print('process-out');print('process-err',file=sys.stderr)"],capture_output=True,text=True)
                self.assertEqual(result.returncode,0)
                process=diag.LoggedProcess([sys.executable,'-c','pass'])
                self.assertEqual(process.wait(timeout=10),0)
            finally:manager.close()
            text=(Path(temp)/'application.log').read_text(encoding='utf-8')
            for token in ('PROCESS_RUN','PROCESS_RESULT','process-out','process-err','PROCESS_STARTED','PROCESS_EXIT'):self.assertIn(token,text)

    def test_overflow_is_explicit(self):
        with tempfile.TemporaryDirectory() as temp:
            manager=diag.start(temp)
            try:
                original=manager.queue.put_nowait
                def full(item):raise queue.Full
                manager.queue.put_nowait=full
                diag.event('RECORD_CANNOT_FIT')
                manager.queue.put_nowait=original
                diag.event('OVERFLOW_RECOVERY')
            finally:manager.close()
            self.assertEqual(manager.dropped,1)
            self.assertIn('LOG_OVERFLOW total_dropped=1',(Path(temp)/'application.log').read_text(encoding='utf-8'))

    def test_pipeline_with_full_tracing_enabled(self):
        import subprocess
        root=Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp:
            code=("import sys,runpy;sys.path.insert(0,sys.argv[1]);import videoai_diagnostics as d;"
                  "m=d.start(sys.argv[2]);runpy.run_path(sys.argv[1]+'/tests/test_pipeline.py',run_name='__main__');m.close()")
            result=subprocess.run([sys.executable,'-c',code,str(root),temp],capture_output=True,text=True,timeout=30)
            self.assertEqual(result.returncode,0,result.stderr)
            application=(Path(temp)/'application.log').read_text(encoding='utf-8')
            frames=(Path(temp)/'frames.log').read_text(encoding='utf-8')
            self.assertIn('FrameStore.record',application)
            self.assertIn('FRAME_DECISION',frames)
            self.assertIn('BATCH_INPUT',frames)
            self.assertIn('BATCH_OUTPUT',frames)
            self.assertIn('DECODE_RESULT',frames)

    @unittest.skipUnless(sys.platform=='win32','Windows named mutex')
    def test_windows_duplicate_instance_does_not_open_another_app(self):
        import subprocess
        root=Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp:
            script=Path(temp)/'filter_people.py'
            self.assertTrue(diag.claim_instance(script))
            code=("import sys,ctypes,types;sys.path.insert(0,sys.argv[1]);import videoai_diagnostics as d;"
                  "original=ctypes.WinDLL;ui=types.SimpleNamespace(FindWindowW=lambda *a:0,ShowWindow=lambda *a:0,"
                  "SetForegroundWindow=lambda *a:0,MessageBoxW=lambda *a:0);"
                  "ctypes.WinDLL=lambda name,**kw:ui if name=='user32' else original(name,**kw);"
                  "sys.exit(0 if not d.claim_instance(sys.argv[2]) else 1)")
            result=subprocess.run([sys.executable,'-c',code,str(root),str(script)],capture_output=True,text=True,timeout=10)
            self.assertEqual(result.returncode,0,result.stderr)

    def test_archive_excludes_media(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);folder=root/'logs'/'session';folder.mkdir(parents=True)
            (folder/'application.log').write_text('OK')
            for name in ['frame.jpg','video.mp4','audio.wav','weights.pt','cache.sqlite3']:(folder/name).write_bytes(b'PRIVATE')
            archive=diag.export_archive(root/'logs',root/'bundle.zip')
            with zipfile.ZipFile(archive) as z:
                self.assertEqual(set(z.namelist()),{'session/application.log','diagnostic_manifest.json'})

if __name__=='__main__':unittest.main()
