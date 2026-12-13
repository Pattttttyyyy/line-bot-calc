import ast
import io
import re
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from eplay_stock import parse_receipt, parse_stock_in, validate_url, fetch_receipt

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

    def test_incomplete_duplicate_mixed_and_inconsistent_receipts_rejected(self):
        for html in (receipt().replace('密碼 2','其他'),receipt().replace('FAKECD000002','FAKECD000001'),
                     receipt().replace('19000','9500'),receipt().replace('10000點','2000點'),
                     receipt().replace('卡號 2','卡號 3'),receipt().replace('FAKEPW000002','bad'),
                     receipt()+'<tr><td>商品名稱</td><td>MyCard 1000點</td></tr>'):
            with self.subTest(html=html[-50:]), self.assertRaises(ValueError): parse_receipt(html)

    def test_exact_host_path_scheme_query_allowlist(self):
        self.assertEqual(validate_url(URL),URL);self.assertEqual(validate_url(FINAL),FINAL)
        for url in ('http://e-play.tw/Abc1234?c=20261212000057',
                    URL.replace('e-Play.tw','e-play.tw.attacker.example'),
                    URL.replace('e-Play.tw','127.0.0.1'),URL.replace('https://','https://x@'),
                    URL+'&next=https://attacker.example',URL+'#bad',URL.replace('tw/','tw:444/'),
                    FINAL.replace('/o/','/admin/')):
            with self.subTest(url=url),self.assertRaises(ValueError):validate_url(url)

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

    def test_all_links_validated_before_network(self):
        with patch('eplay_stock.fetch_receipt') as fetch,self.assertRaises(ValueError):
            parse_stock_in(['入庫',URL,'http://127.0.0.1/secret'],'',str)
        fetch.assert_not_called()

    def test_redirect_to_unapproved_host_never_requested(self):
        opener=Mock();opener.open.side_effect=HTTPError(URL,302,'redirect',{'Location':'https://127.0.0.1/private'},io.BytesIO())
        with patch('eplay_stock.build_opener',return_value=opener),self.assertRaises(ValueError):
            fetch_receipt(URL,10**12)
        self.assertEqual(opener.open.call_count,1)

    def test_adapter_uses_link_parser_before_legacy_serial_parser(self):
        tree=ast.parse(Path(__file__).with_name('app.py').read_text())
        fn=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='parse_supplier_stock_in')
        ns={'re':re,'resolve_quick_product_alias':str}
        exec(compile(ast.Module(body=[fn],type_ignores=[]),'<supplier>','exec'),ns)
        with patch('eplay_stock.fetch_receipt',return_value=receipt()):
            self.assertEqual(ns[fn.name](['入庫',URL])['total'],2)


if __name__=='__main__':unittest.main()
