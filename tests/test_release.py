"""Offline packaging tests: payload, exact source bytes and deterministic build."""
import base64
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT=Path(__file__).resolve().parents[1]
FILES=['filter_people.py','videoai_diagnostics.py','videoai_launcher.py','Start_VideoAI.cmd','Build_TensorRT.cmd','build_tensorrt.pyw','cooler_boost_control.ps1','VideoAI_README.txt']

class ReleaseTests(unittest.TestCase):
    def build(self,path,version='v1.2.3',commit='a'*40):
        return subprocess.run([sys.executable,str(ROOT/'tools/build_release.py'),'--version',version,'--commit',commit,'--output',str(path)],capture_output=True,text=True,encoding='utf-8',errors='replace')

    def test_round_trip_and_reproducibility(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'VideoAI_install.cmd'
            result=self.build(path)
            self.assertEqual(result.returncode,0,result.stderr)
            first=path.read_bytes()
            self.assertEqual(first.count(b'\r\n'),first.count(b'\n'))
            self.assertTrue(first.startswith(b'@echo off\r\n'))
            text=first.decode('utf-8')
            self.assertIn('exit /b\r\n#<VIDEOAI_PS>',text)
            script=re.search(r'(?ms)^#<VIDEOAI_PS>\r?\n(.*?)^#</VIDEOAI_PS>',text).group(1)
            payload=base64.b64decode(re.search(r'(?ms)^#<VIDEOAI_PAYLOAD>\r?\n(.*?)^#</VIDEOAI_PAYLOAD>',text).group(1))
            expected=re.search(r"\$hash -ne '([0-9a-f]{64})'",script).group(1)
            self.assertEqual(hashlib.sha256(payload).hexdigest(),expected)
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                self.assertIsNone(archive.testzip())
                self.assertEqual(archive.namelist(),FILES+['release-info.json'])
                for name in FILES:self.assertEqual(archive.read(name),(ROOT/name).read_bytes())
                self.assertEqual(json.loads(archive.read('release-info.json')),{'application':'VideoAI','version':'v1.2.3','commit':'a'*40})
            self.assertIn("release='v1.2.3'",script)
            result=self.build(path)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual(path.read_bytes(),first)

    def test_rejects_unsafe_metadata(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'bad.cmd'
            self.assertNotEqual(self.build(path,version="v1';throw 'bad").returncode,0)
            self.assertNotEqual(self.build(path,commit='not-a-sha').returncode,0)
            self.assertFalse(path.exists())

if __name__=='__main__':unittest.main()
