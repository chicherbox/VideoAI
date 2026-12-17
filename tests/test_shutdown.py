"""Lifecycle evidence and an independent launcher must survive GUI termination."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import videoai_diagnostics as d
import videoai_launcher as launcher

class ShutdownTests(unittest.TestCase):
    def test_supervisor_records_nonzero_child_exit(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);script=root/'app.py'
            script.write_text("import sys;print('before-failure',flush=True);sys.exit(3)")
            self.assertEqual(launcher.supervise(script,root/'logs'),3)
            folder=next((root/'logs').iterdir())
            state=json.loads((folder/'process.json').read_text())
            self.assertEqual(state['returncode'],3);self.assertEqual(state['returncode_hex'],'0x00000003')
            self.assertIn('CHILD_EXIT',(folder/'supervisor.log').read_text())
            self.assertIn('before-failure',(folder/'child_output.log').read_text())

    def test_supervisor_observes_abrupt_exit_without_python_cleanup(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);script=root/'app.py';script.write_text('import os;os._exit(17)')
            self.assertEqual(launcher.supervise(script,root/'logs'),17)
            state=json.loads(next((root/'logs').rglob('process.json')).read_text())
            self.assertEqual(state['returncode'],17)

    def test_close_evidence_bypasses_queue_and_deep_mode_is_optional(self):
        with tempfile.TemporaryDirectory() as temp:
            manager=d.start(temp)
            try:
                @d.trace
                def outer():d.lifecycle('GUI_CLOSE_REQUEST',origin='test')
                outer()
                evidence=(Path(temp)/'lifecycle.log').read_text()
                self.assertIn('GUI_CLOSE_REQUEST',evidence);self.assertIn('outer',evidence)
                @d.trace
                def core():return 1
                deep=d.trace(lambda:2,deep=True)
                d.set_deep_trace(False);n=manager.sequence;self.assertEqual(deep(),2);self.assertEqual(manager.sequence,n)
                core();self.assertGreater(manager.sequence,n)
            finally:d.set_deep_trace(True);manager.close()

    def test_archive_keeps_matching_observer_after_a_restart(self):
        import zipfile
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)/'logs';root.mkdir()
            for index,name in enumerate(('launcher_old','old_gui','launcher_new','new_gui')):
                folder=root/name;folder.mkdir();(folder/'application.log').write_text('log')
                if name=='launcher_old':(folder/'process.json').write_text(json.dumps({'child_pid':1234,'returncode':17}))
                if name=='old_gui':(folder/'session.json').write_text(json.dumps({'pid':1234}))
                os.utime(folder,(1000+index,1000+index))
            result=d.export_archive(root,Path(temp)/'bundle.zip')
            with zipfile.ZipFile(result) as z:self.assertIn('launcher_old/process.json',z.namelist())

    @unittest.skipUnless(sys.platform=='win32','Windows Tk lifecycle')
    def test_tk_close_has_origin_and_stacks(self):
        import types
        cv=types.ModuleType('cv2');cv.setNumThreads=lambda count:None
        sys.modules['cv2']=cv;sys.modules['numpy']=types.ModuleType('numpy')
        spec=importlib.util.spec_from_file_location('shutdown_app',Path(__file__).resolve().parents[1]/'filter_people.py')
        appmodule=importlib.util.module_from_spec(spec);sys.modules[spec.name]=appmodule;spec.loader.exec_module(appmodule)
        with tempfile.TemporaryDirectory() as temp:
            manager=d.start(temp);app=None
            try:
                app=appmodule.Application();app.root.withdraw()
                callback=app.root.protocol('WM_DELETE_WINDOW');app.root.tk.call(callback)
                app.run()
            finally:
                manager.close()
            events=[json.loads(line)['event'] for line in (Path(temp)/'lifecycle.log').read_text(encoding='utf-8').splitlines()]
            for event in ('GUI_CLOSE_REQUEST','TK_ROOT_DESTROY_CALL','TCL_ROOT_DESTROY','TK_ROOT_DESTROY_EVENT','MAINLOOP_RETURN'):self.assertIn(event,events)
            text=(Path(temp)/'lifecycle.log').read_text(encoding='utf-8')
            self.assertIn('WM_DELETE_WINDOW',text)

if __name__=='__main__':unittest.main()
