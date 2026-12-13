import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch
import eplay_connectivity as probe


class ConnectivityTests(unittest.TestCase):
    def setUp(self):
        probe._CACHE=None;probe._EXPIRES=0

    def test_only_fixed_roots_are_read_and_result_cached(self):
        with patch('eplay_connectivity._read',side_effect=lambda pair:dict(host=pair[0].split('/')[2],client=pair[1],status=503)) as read:
            first=probe.report();second=probe.report()
        self.assertIs(first,second);self.assertEqual(read.call_count,7)
        self.assertEqual({call.args[0][0] for call in read.call_args_list},set(probe.ROOTS+probe.HOST_CONTROLS))
        self.assertTrue(all('/?' not in root for root in probe.ROOTS))

    def test_response_body_and_arbitrary_headers_never_exported(self):
        data=b'<title>Service Unavailable</title> PRIVATE_CARD_AND_URL'
        result=probe._classify(data,{'Server':'nginx PRIVATE_HEADER','Location':'https://private.invalid/SECRET'})
        self.assertEqual(result['server_class'],'nginx')
        self.assertIn('service_unavailable',result['signatures'])
        self.assertNotIn('PRIVATE',str(result));self.assertNotIn('SECRET',str(result))

    def test_caller_cannot_choose_target_or_trigger_query_requests(self):
        tree=ast.parse(Path(__file__).with_name('app.py').read_text())
        fn=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='eplay_connectivity_report');fn.decorator_list=[]
        ns={'request':SimpleNamespace(query_string=b'url=http://127.0.0.1/')}
        exec(compile(ast.Module(body=[fn],type_ignores=[]),'<route>','exec'),ns)
        with patch('eplay_connectivity.report') as report:
            self.assertEqual(ns[fn.name]()[1],400);report.assert_not_called()

    def test_network_error_does_not_expose_message(self):
        with patch('eplay_connectivity.build_opener',side_effect=RuntimeError('PRIVATE_PROXY_CREDENTIAL')):
            result=probe._read((probe.ROOTS[0],'urllib'))
        self.assertEqual(result['error'],'RuntimeError');self.assertNotIn('PRIVATE',str(result))


if __name__=='__main__':unittest.main()
