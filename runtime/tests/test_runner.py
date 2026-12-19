import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('runner', Path(__file__).resolve().parents[1] / 'guest/runner.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class RequestValidationTests(unittest.TestCase):
    def test_supported_languages(self):
        for language in ('python', 'javascript', 'bash', 'c', 'cpp', 'java', 'rust', 'lean4'):
            self.assertEqual(runner.validate({'language': language, 'code': 'example'}), (language, 'example'))

    def test_stdin_is_optional_bounded_utf8_text(self):
        self.assertEqual(runner.validate({'language':'python','code':'input()','stdin':'한글\n'}),('python','input()'))
        for value in [None, 123, '한'*22000]:
            with self.assertRaises(ValueError):runner.validate({'language':'python','code':'','stdin':value})

    def test_rejects_unknown_language_extra_fields_and_large_utf8(self):
        for request in ({'language': 'ruby', 'code': ''},
                        {'language': 'bash', 'code': '', 'command': 'unexpected'},
                        {'language': 'python', 'code': '한' * 22000}):
            with self.assertRaises(ValueError):
                runner.validate(request)


    def test_variables_are_named_bounded_and_never_replace_what_the_workers_need(self):
        self.assertEqual(runner.validate({'language':'python','code':'','env':{'API_URL':'값 = 1'}}),('python',''))
        for env in (['A=1'],{'A':1},{'1A':'x'},{'A-B':'x'},{'PATH':'/x'},{'AGORA_STDIN_FD':'9'},{'A':'x\0y'},{'A':'한'*6000},{f'A{n}':'' for n in range(65)}):
            with self.assertRaises(ValueError,msg=str(env)[:60]):runner.validate({'language':'python','code':'','env':env})

    def test_only_workers_that_run_code_in_process_keep_their_first_environment(self):
        fixed=lambda language,**config:runner.fixed_environment(language,runner.options.normalize(language,config))
        self.assertTrue(fixed('java'));self.assertTrue(fixed('cpp'));self.assertTrue(fixed('c',engine='clang21'))
        for language,config in (('cpp',{'engine':'gcc14'}),('java',{'executionMode':'precompiled'}),('python',{}),('javascript',{}),('bash',{}),('lean4',{})):
            self.assertFalse(fixed(language,**config),language)

    def test_shell_variables_are_quoted_and_the_previous_ones_restored(self):
        import subprocess
        script=runner.shell_variables({'OLD':'1','LANG':'x'},{'NEW':'a\'b $(id) `id`'},{'LANG':'C.UTF-8'})
        result=subprocess.run(['bash','-c',script+'printf "%s|%s|%s" "$NEW" "${OLD-unset}" "$LANG"'],env={'OLD':'1','LANG':'x'},capture_output=True,text=True)
        self.assertEqual(result.stdout,"a'b $(id) `id`|unset|C.UTF-8")


class Python314CommandTests(unittest.TestCase):
    def test_python314_uses_isolated_packages_and_matching_shared_library(self):
        command,env=runner.worker_command('python',{'engine':'py314'},'3')
        self.assertEqual(command[0],'/opt/python/3.14/bin/python3.14')
        self.assertEqual(env['PYTHONPATH'],'/workspace/.python/3.14')
        self.assertEqual(env['PIP_TARGET'],'/workspace/.python/3.14')
        self.assertEqual(env['LD_LIBRARY_PATH'],'/opt/python/3.14/lib')

class Python315CommandTests(unittest.TestCase):
    def test_python315_uses_separate_packages_and_matching_shared_library(self):
        command,env=runner.worker_command('python',{'engine':'py315'},'3')
        self.assertEqual(command[0],'/opt/python/3.15/bin/python3.15')
        self.assertEqual(env['PYTHONPATH'],'/workspace/.python/3.15')
        self.assertEqual(env['PIP_TARGET'],'/workspace/.python/3.15')
        self.assertEqual(env['LD_LIBRARY_PATH'],'/opt/python/3.15/lib')

if __name__ == '__main__':
    unittest.main()
