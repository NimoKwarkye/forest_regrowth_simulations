import subprocess
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import launcher
import install

class LauncherTests(unittest.TestCase):
    def test_launcher_preserves_arguments_and_directory(self):
        with patch.object(launcher.sys, 'argv', ['regrowth', 'validate', '--study', '/path with spaces/study.json']), patch.object(launcher.subprocess, 'call', return_value=0) as call:
            self.assertEqual(launcher.main(), 0)
            self.assertEqual(call.call_args.args[0][-3:], ['validate', '--study', '/path with spaces/study.json'])
            self.assertNotIn('cwd', call.call_args.kwargs)

    def test_install_does_not_overwrite_another_command(self):
        with tempfile.TemporaryDirectory() as temp:
            target=Path(temp)/'regrowth';target.write_text('existing command')
            with patch.object(install.sys, 'platform', 'linux'), patch.object(install.shutil, 'which', return_value='/bin/uv'), patch.object(install.subprocess, 'run') as run:
                with self.assertRaisesRegex(RuntimeError, 'unrelated launcher'):
                    install.install(Path(temp))
                self.assertEqual(target.read_text(), 'existing command')
                run.assert_not_called()


class UpdateIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name);self.origin=self.base/'origin';self.checkout=self.base/'checkout'
        self.origin.mkdir()
        self.command(self.origin,'init','-b','main')
        self.configure(self.origin)
        (self.origin/'config.json').write_text('base\n')
        (self.origin/'code.py').write_text('old\n')
        self.command(self.origin,'add','.');self.command(self.origin,'commit','-m','initial')
        self.command(self.base,'clone',str(self.origin),str(self.checkout));self.configure(self.checkout)
        self.real_run=subprocess.run

    def command(self,path,*args):
        return subprocess.check_output(['git','-C',str(path),*args],text=True,stderr=subprocess.STDOUT).strip()

    def configure(self,path):
        self.command(path,'config','user.name','Test')
        self.command(path,'config','user.email','test@example.invalid')

    def upstream(self,name,text):
        (self.origin/name).write_text(text)
        self.command(self.origin,'add',name);self.command(self.origin,'commit','-m','update')

    def update(self,fail_pull=False):
        def run(args,**kwargs):
            if args[0]=='uv':return subprocess.CompletedProcess(args,0)
            if fail_pull and 'pull' in args:raise subprocess.CalledProcessError(1,args)
            return self.real_run(args,**kwargs)
        with patch.object(launcher,'ROOT',self.checkout.resolve()), patch.object(shutil,'which',return_value='uv'), patch.object(subprocess,'run',side_effect=run):
            launcher.update()

    def test_update_restores_staged_untracked_and_existing_stash(self):
        (self.checkout/'config.json').write_text('older saved edit\n')
        self.command(self.checkout,'stash','push','-m','existing stash')
        old=self.command(self.checkout,'rev-parse','refs/stash')
        (self.checkout/'config.json').write_text('local settings\n')
        self.command(self.checkout,'add','config.json')
        (self.checkout/'notes.txt').write_text('local notes\n')
        self.upstream('code.py','new\n');self.update()
        self.assertEqual((self.checkout/'code.py').read_text(),'new\n')
        self.assertEqual((self.checkout/'config.json').read_text(),'local settings\n')
        self.assertEqual((self.checkout/'notes.txt').read_text(),'local notes\n')
        self.assertEqual(self.command(self.checkout,'diff','--cached','--name-only'),'config.json')
        self.assertEqual(self.command(self.checkout,'rev-parse','refs/stash'),old)

    def test_conflict_retains_stash(self):
        (self.checkout/'config.json').write_text('local settings\n')
        self.upstream('config.json','upstream settings\n')
        with self.assertRaisesRegex(RuntimeError,'retained'):self.update()
        self.assertIn('config.json',self.command(self.checkout,'diff','--name-only','--diff-filter=U'))
        self.assertTrue(self.command(self.checkout,'stash','list'))

    def test_failed_pull_restores_changes(self):
        (self.checkout/'config.json').write_text('local settings\n')
        with self.assertRaises(subprocess.CalledProcessError):self.update(fail_pull=True)
        self.assertEqual((self.checkout/'config.json').read_text(),'local settings\n')
        self.assertEqual(self.command(self.checkout,'stash','list'),'')
