import ast
import io
import re
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from eplay_stock import parse_receipt, parse_stock_in, validate_url, fetch_receipt, import_batches

URL='https://e-Play.tw/Abc1234?c=20261212000057'
FINAL='https://emms.free-card.com.tw/o/'+'A'*32+'?c=20261212000057'


def receipt(quantity=2):
    rows=[('商品名稱','MyCard 10000點(特價95折)'),('商品單價','9,500'),('交易總金額',str(9500*quantity))]
    for i in range(1,quantity+1):
        rows += [(f'卡號 {i}',f'FAKECD{i:06d}'),(f'密碼 {i}',f'FAKEPW{i:06d}')]
    return '<table>'+''.join('<tr><td>'+k+'</td><td>'+v+'<input value="複製"></td></tr>' for k,v in rows)+'</table>'


class EplayTests(unittest.TestCase):
    def test_parse_complete_pairs_and_product_without_reading_buttons(self):
        result=parse_receipt(receipt())
        self.assertEqual(result['product'],'MY1萬')
        self.assertEqual(result['serials'],['FAKECD000001 FAKEPW000001','FAKECD000002 FAKEPW000002'])
        self.assertEqual(result['total'],2)

    def test_canonical_host_is_used_on_initial_and_redirected_requests(self):
        self.assertEqual(validate_url(URL.replace('tw/','tw:443/')),URL.replace('e-Play.tw','e-play.tw'))
        opener=Mock();opener.open.side_effect=[HTTPError(URL,302,'redirect',
            {'Location':FINAL.replace('emms.free-card.com.tw','EMMS.Free-Card.com.tw:443')},io.BytesIO()),self.response()]
        with patch('eplay_stock.build_opener',return_value=opener):
            self.assertEqual(parse_receipt(fetch_receipt(URL,10**12))['total'],2)
        requests=[call.args[0] for call in opener.open.call_args_list]
        self.assertEqual([request.host for request in requests],['e-play.tw','emms.free-card.com.tw'])
        self.assertEqual(requests[1].full_url,FINAL)

    def test_incomplete_duplicate_mixed_and_inconsistent_receipts_rejected(self):
        for html in (receipt().replace('密碼 2','其他'),receipt().replace('FAKECD000002','FAKECD000001'),
                     receipt().replace('19000','9500'),receipt().replace('10000點','2000點'),
                     receipt().replace('卡號 2','卡號 3'),receipt().replace('FAKEPW000002','bad'),
                     receipt()+'<tr><td>商品名稱</td><td>MyCard 1000點</td></tr>'):
            with self.subTest(html=html[-50:]), self.assertRaises(ValueError): parse_receipt(html)

    def test_exact_host_path_scheme_query_allowlist(self):
        self.assertEqual(validate_url(URL),URL.replace('e-Play.tw','e-play.tw'));self.assertEqual(validate_url(FINAL),FINAL)
        for url in ('http://e-play.tw/Abc1234?c=20261212000057',
                    URL.replace('e-Play.tw','e-play.tw.attacker.example'),
                    URL.replace('e-Play.tw','127.0.0.1'),URL.replace('https://','https://x@'),
                    URL+'&next=https://attacker.example',URL+'#bad',URL.replace('tw/','tw:444/'),
                    FINAL.replace('/o/','/admin/')):
            with self.subTest(url=url),self.assertRaises(ValueError):validate_url(url)

    def test_3290_and_supplier_url_safe_symbols(self):
        self.assertEqual(parse_receipt(receipt().replace('10000點', '3290點'))['product'], 'MY3290')
        for code in ('_ab-c12', '9-ei3b1'):
            self.assertEqual(validate_url('https://e-Play.tw/'+code+'?c=20261217000001'),
                             'https://e-play.tw/'+code+'?c=20261217000001')
        for code in ('../abcd', 'abc%2fd', 'abc.def', 'abcdef', 'abcdefgh'):
            with self.assertRaises(ValueError):
                validate_url('https://e-play.tw/'+code+'?c=20261217000001')
        with self.assertRaises(ValueError):
            parse_receipt(receipt().replace('10000點', '3291點'))

    def test_explicit_command_title_and_product_checks(self):
        resolve=lambda p: {'mycard10000':'MY1萬','MY1萬':'MY1萬','MY1000':'MY1000'}.get(p,p)
        for lines,product in ((['入庫','[e-PLAY]您的商品購買明細',URL],''),(['入庫 MY1萬',URL],'MY1萬'),(['入庫 '+URL],URL)):
            with patch('eplay_stock.fetch_receipt',return_value=receipt()) as fetch:
                self.assertEqual(parse_stock_in(lines,product,resolve)['total'],2)
                fetch.assert_called_once()
        for lines,product in ((['入庫 MY1000',URL],'MY1000'),(['入庫',URL,'FAKECD BAD'],''),(['入庫',URL,URL],'')):
            with patch('eplay_stock.fetch_receipt',return_value=receipt()),self.assertRaises(ValueError):
                parse_stock_in(lines,product,resolve)
        with patch('eplay_stock.fetch_receipt',side_effect=[receipt(),receipt()]),self.assertRaises(ValueError):
            parse_stock_in(['入庫',URL,URL.replace('Abc1234','Bbc1234')],'',resolve)

    def test_mixed_denominations_grouped_and_explicit_product_rejected(self):
        small=receipt(1).replace('10000點','1000點').replace('FAKECD000001','OTHERD000001')
        links=[URL,URL.replace('Abc1234','Bbc1234')]
        with patch('eplay_stock.fetch_receipt',side_effect=[receipt(),small]):
            result=parse_stock_in(['入庫']+links,'',str)
        self.assertEqual([(b['product'],len(b['serials'])) for b in result['batches']], [('MY1000',1),('MY1萬',2)])
        with patch('eplay_stock.fetch_receipt',side_effect=[receipt(),small]),self.assertRaises(ValueError):
            parse_stock_in(['入庫 MY1萬']+links,'MY1萬',str)

    def test_all_products_share_transaction_and_mirror_only_after_commit(self):
        conn=Mock(); operations=[]
        conn.commit.side_effect=lambda:operations.append('commit')
        def stock(operator,context,product,serials,**kwargs):
            self.assertIs(kwargs['transaction'],conn)
            operations.append(product)
            return dict(ok=True,product={'code':product},batch_no=product+'-FAKE',added=serials,duplicates=[],stock=len(serials))
        def mirror(*args,**kwargs):
            self.assertIn('commit',operations)
            return True
        ns=dict(get_db=lambda:conn,get_operator=lambda e:'admin',get_context_id=lambda e:'group',
            stock_in_serials=Mock(side_effect=stock),append_product_stock_in=Mock(side_effect=mirror),reply=Mock())
        batches=[dict(product='MY1000',serials=['FAKE']),dict(product='MY1萬',serials=['FAKE2'])]
        import_batches(None,ns,batches,'EP')
        self.assertEqual(operations,['MY1000','MY1萬','commit'])
        conn.commit.assert_called_once();conn.rollback.assert_not_called();conn.close.assert_called_once()
        self.assertEqual(ns['append_product_stock_in'].call_count,2)
        self.assertIn('逐批',ns['reply'].call_args.args[1])

    def test_later_product_failure_rolls_back_without_sheet_or_success_reply(self):
        for failure in (dict(ok=False),RuntimeError('database unavailable')):
            conn=Mock();stock=Mock(side_effect=[dict(ok=True),failure])
            ns=dict(get_db=lambda:conn,get_operator=lambda e:'admin',get_context_id=lambda e:'group',
                stock_in_serials=stock,append_product_stock_in=Mock(),reply=Mock())
            with self.assertRaises((ValueError,RuntimeError)):
                import_batches(None,ns,[dict(product='MY1000',serials=['FAKE']),dict(product='MY1萬',serials=['FAKE2'])],'')
            conn.rollback.assert_called_once();conn.commit.assert_not_called();conn.close.assert_called_once()
            ns['append_product_stock_in'].assert_not_called();ns['reply'].assert_not_called()

    def test_sheet_failure_reports_committed_stock_without_retrying_insert(self):
        conn=Mock();ns=dict(get_db=lambda:conn,get_operator=lambda e:'admin',get_context_id=lambda e:'group',
            stock_in_serials=Mock(return_value=dict(ok=True,product={'code':'MY1000'},batch_no='FAKE',added=['FAKE'],duplicates=[],stock=1)),
            append_product_stock_in=Mock(side_effect=RuntimeError()),reply=Mock())
        import_batches(None,ns,[dict(product='MY1000',serials=['FAKE'])],'')
        conn.commit.assert_called_once();conn.rollback.assert_not_called()
        ns['stock_in_serials'].assert_called_once()
        self.assertIn('資料庫已入庫',ns['reply'].call_args.args[1])

    def test_all_links_validated_before_network(self):
        with patch('eplay_stock.fetch_receipt') as fetch,self.assertRaises(ValueError):
            parse_stock_in(['入庫',URL,'http://127.0.0.1/secret'],'',str)
        fetch.assert_not_called()

    def test_redirect_to_unapproved_host_never_requested(self):
        opener=Mock();opener.open.side_effect=HTTPError(URL,302,'redirect',{'Location':'https://127.0.0.1/private'},io.BytesIO())
        with patch('eplay_stock.build_opener',return_value=opener),self.assertRaises(ValueError):
            fetch_receipt(URL,10**12)
        self.assertEqual(opener.open.call_count,1)

    def response(self):
        response=Mock();response.__enter__=Mock(return_value=response);response.__exit__=Mock(return_value=False)
        response.headers={'Content-Type':'text/html; charset=utf-8'}
        response.read.return_value=receipt().encode()
        return response

    def test_transient_http_failure_retries_without_exposing_receipt_url(self):
        opener=Mock();opener.open.side_effect=[HTTPError(URL,503,'temporary',{},io.BytesIO()),self.response()]
        with patch('eplay_stock.build_opener',return_value=opener),patch('eplay_stock.time.sleep'),patch('builtins.print') as log:
            self.assertEqual(parse_receipt(fetch_receipt(URL,10**12))['total'],2)
        self.assertEqual(opener.open.call_count,2)
        self.assertNotIn(URL,str(log.call_args_list))

    def test_forbidden_and_missing_receipts_are_not_retried(self):
        for status in (403,404,410):
            opener=Mock();opener.open.side_effect=HTTPError(URL,status,'denied',{},io.BytesIO())
            with patch('eplay_stock.build_opener',return_value=opener),patch('builtins.print'),self.assertRaisesRegex(ValueError,str(status)):
                fetch_receipt(URL,10**12)
            self.assertEqual(opener.open.call_count,1)

    def test_network_retry_and_body_read_failure_stay_bounded(self):
        opener=Mock();opener.open.side_effect=[TimeoutError(),self.response()]
        with patch('eplay_stock.build_opener',return_value=opener),patch('builtins.print'):
            self.assertEqual(parse_receipt(fetch_receipt(URL,10**12))['total'],2)
        opener=Mock();opener.open.side_effect=TimeoutError()
        with patch('eplay_stock.build_opener',return_value=opener),patch('builtins.print'),self.assertRaises(ValueError):
            fetch_receipt(URL,10**12)
        self.assertEqual(opener.open.call_count,3)
        response=self.response();response.read.side_effect=TimeoutError()
        opener=Mock();opener.open.side_effect=[response,self.response()]
        with patch('eplay_stock.build_opener',return_value=opener),patch('builtins.print'):
            self.assertEqual(parse_receipt(fetch_receipt(URL,10**12))['total'],2)

    def test_link_failure_reports_index_and_never_reaches_import(self):
        def fetch(url, deadline):
            if 'Bbc1234' in url:raise ValueError('HTTP 503')
            return receipt()
        with patch('eplay_stock.fetch_receipt',side_effect=fetch),self.assertRaisesRegex(ValueError,'第 2 個連結'):
            parse_stock_in(['入庫',URL,URL.replace('Abc1234','Bbc1234')],'',str)

    def test_adapter_uses_link_parser_before_legacy_serial_parser(self):
        tree=ast.parse(Path(__file__).with_name('app.py').read_text())
        fn=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='parse_supplier_stock_in')
        ns={'re':re,'resolve_quick_product_alias':str}
        exec(compile(ast.Module(body=[fn],type_ignores=[]),'<supplier>','exec'),ns)
        with patch('eplay_stock.fetch_receipt',return_value=receipt()):
            self.assertEqual(ns[fn.name](['入庫',URL])['total'],2)


if __name__=='__main__':unittest.main()
