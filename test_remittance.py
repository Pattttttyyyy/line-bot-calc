import io
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from PIL import Image
from group_credit import CreditError
from remittance import (parse_receipt, ocr_image, download_image, handle_image,
                        handle_text, receipt_text, sync_receipts, KINDS, duplicate_hint_conditions,
                        green_receipt_image, postal_receipt_image)

RAW = '''交易成功
交易日期 2026/01/02 12:34:56
轉帳金額
$5,000
轉出帳號 臺幣活期存款
000**0*1234
餘額 ****
轉入帳號
807 永豐商業銀行
00000000000123
轉入戶名 測試商店
手續費 $15
'''

POSTAL_RAW='''000000-0001234-5
立即轉帳
115/12/25
跨行
016 高雄銀行
00000000000123
測試公司
1151225TR1234567
115/12/25 - 21:17:18
轉帳金額
4,525
'''

STATEMENT_RAW='''臺幣活存帳戶明細
臺幣活期存款 $658,908
00000000000123
交易明細 預約轉帳管理
25 IATM轉入 $27,450
822-****1146
25 IATM轉入 $4,525
700-****2345
轉出帳號 700 中華郵政股份有限公司
000000000002345
交易時間 2026/12/25 21:17:28
餘額 $631,458
備忘錄 測試
25 IATM轉入 $18,300
006-****7818
'''


class ReceiptParsingTests(unittest.TestCase):
    def test_postal_unlabelled_table_is_pending_metadata(self):
        self.assertEqual(parse_receipt(POSTAL_RAW),dict(amount='4525.00',when='2026/12/25 21:17:18',
            payer_tail='2345',bank='高雄銀行',payee_tail='00123',fee=None))
        self.assertIsNone(parse_receipt(POSTAL_RAW.replace('4,525',''))['amount'])
        self.assertIsNone(parse_receipt(POSTAL_RAW+'\n9,000')['amount'])

    def test_postal_table_requires_reference_both_accounts_and_date(self):
        for missing in ('1151225TR1234567','000000-0001234-5','016 高雄銀行','00000000000123','跨行'):
            self.assertIsNone(parse_receipt(POSTAL_RAW.replace(missing,'')))
        for extra in ('交易失敗','預約轉帳','匯款辨識｜待核對','可用餘額100,000'):
            self.assertIsNone(parse_receipt(POSTAL_RAW+'\n'+extra))
        self.assertIsNone(parse_receipt(POSTAL_RAW.replace('115/12/25\n','115/12/24\n',1)))

    def test_incoming_statement_selects_only_expanded_amount(self):
        self.assertEqual(parse_receipt(STATEMENT_RAW),dict(amount='4525.00',when='2026/12/25 21:17:28',
            payer_tail='2345',bank=None,payee_tail='00123',fee=None))
        self.assertEqual(parse_receipt(STATEMENT_RAW.replace('有限公司\n','有限公司\n\n'))['amount'],'4525.00')

    def test_statement_does_not_guess_collapsed_or_multiple_expanded_items(self):
        self.assertIsNone(parse_receipt(STATEMENT_RAW.replace('轉出帳號','未知欄位')))
        self.assertIsNone(parse_receipt(STATEMENT_RAW.replace('交易時間','未知欄位')))
        second='''轉出帳號700中華郵政股份有限公司
000000000009876
交易時間2026/12/25 22:17:28
'''
        self.assertIsNone(parse_receipt(STATEMENT_RAW+second))

    def test_familiar_account_hint_is_only_a_hint(self):
        r=dict(parse_receipt(RAW),reference='R'+'A'*16,state=KINDS[0],payer_hint='小魚常用帳戶提示')
        self.assertIn('小魚常用帳戶提示',receipt_text(r))
        self.assertIn('不會自動加帳',receipt_text(r))

    def test_postal_table_isolated_from_surrounding_chat(self):
        from PIL import ImageDraw
        image=Image.new('RGB',(700,1500),'white');draw=ImageDraw.Draw(image)
        draw.rectangle((80,400,84,930),fill=(100,190,230))
        draw.rectangle((80,900,340,930),fill=(100,190,230))
        isolated=postal_receipt_image(image)
        self.assertIsNotNone(isolated)
        self.assertLess(isolated.width,350)
        self.assertLess(isolated.height,650)
        self.assertIsNone(postal_receipt_image(Image.new('RGB',(700,1500),'white')))

    def test_segmented_masked_account_preserves_visible_tail_only(self):
        raw=RAW.replace('000**0*1234','6228-**-***96-2-00')
        self.assertEqual(parse_receipt(raw)['payer_tail'],'6200')
        self.assertIsNone(parse_receipt(raw.replace('***96-2-00','***96-*-00'))['payer_tail'])
        self.assertEqual(parse_receipt(RAW.replace('000**0*1234','0000-0012-34'))['payer_tail'],'1234')

    def test_compact_receipt_ocr_label_variants(self):
        raw=RAW.replace('轉出帳號','塌出帳號').replace('轉入帳號','塌入帳號').replace('手續費','手疆習')
        self.assertEqual(parse_receipt(raw),parse_receipt(RAW))
        self.assertIsNone(parse_receipt(raw.replace('交易成功','交易失敗')))

    def test_green_panel_keeps_original_color(self):
        from PIL import ImageDraw
        image=Image.new('RGB',(700,1500),'white')
        ImageDraw.Draw(image).rectangle((80,700,340,960),fill=(120,190,155))
        self.assertIn((120,190,155),set(green_receipt_image(image).getdata()))

    def test_third_pass_fills_fee_without_resurrecting_conflicting_amount(self):
        image=io.BytesIO();Image.new('RGB',(300,500),'white').save(image,format='PNG')
        first=RAW.replace('手續費 $15','')
        second=first.replace('$5,000','$6,000')
        with patch('remittance.subprocess.run',side_effect=[SimpleNamespace(stdout=first),SimpleNamespace(stdout=second),SimpleNamespace(stdout=RAW)]):
            fields=ocr_image(image.getvalue())
        self.assertIsNone(fields['amount'])
        self.assertEqual(fields['fee'],'15.00')

    def test_green_bank_yellow_amount_with_unreadable_label(self):
        raw='交易成功\nSAGE 016高雄銀行\n轉入帳號00000000000123\nUnknownLabel TWD 9,151\n交易時間2026/01/02 23:44:18\n轉出帳號[遮住]\n手續費15'
        self.assertEqual(parse_receipt(raw),dict(amount='9151.00',when='2026/01/02 23:44:18',
            payer_tail=None,bank='高雄銀行',payee_tail='00123',fee='15.00'))
        self.assertIsNone(parse_receipt(raw.replace('交易成功','交易失敗')))
        self.assertIsNone(parse_receipt(raw+'\nUnknownLabel TWD 1,234')['amount'])
        self.assertIsNone(parse_receipt(raw.replace('016高雄銀行','999其他銀行'))['amount'])
        self.assertIsNone(parse_receipt(raw.replace('轉入帳號00000000000123',''))['amount'])
        self.assertIsNone(parse_receipt(raw.replace('交易時間2026/01/02 23:44:18',''))['amount'])
        self.assertEqual(parse_receipt(raw+'\n可用餘額TWD99999')['amount'],'9151.00')

    def test_green_bank_original_labels(self):
        raw='交易成功\n轉入行庫016高雄銀行\n轉入帳號00000000000123\n轉帳金額TWD9,151\n交易時間2026/01/02 23:44:18\n手續費15'
        self.assertEqual(parse_receipt(raw)['amount'],'9151.00')
        self.assertEqual(parse_receipt(raw)['bank'],'高雄銀行')
        self.assertIsNone(parse_receipt(raw.replace('TWD9,151','TWD9.151'))['amount'])

    def test_one_green_panel_isolated_from_surrounding_chat(self):
        from PIL import ImageDraw
        image=Image.new('RGB',(700,1500),'white');draw=ImageDraw.Draw(image)
        draw.rectangle((80,700,340,960),fill=(120,190,155))
        isolated=green_receipt_image(image)
        self.assertIsNotNone(isolated)
        self.assertLess(isolated.width,350)
        self.assertLess(isolated.height,700)
        self.assertIsNone(green_receipt_image(Image.new('RGB',(700,1500),'white')))
        draw.rectangle((80,150,340,410),fill=(120,190,155))
        self.assertIsNone(green_receipt_image(image))

    def test_duplicate_hint_requires_known_time_or_payer_never_payee(self):
        original=dict(when='2026/01/02 12:34:56',payer_tail='1234',payee_tail='00123')
        self.assertEqual(duplicate_hint_conditions(original,original),['匯款時間','付款末四碼'])
        self.assertEqual(duplicate_hint_conditions(original,dict(original,when=None)),['付款末四碼'])
        self.assertEqual(duplicate_hint_conditions(original,dict(original,payer_tail=None)),['匯款時間'])
        self.assertEqual(duplicate_hint_conditions(original,dict(original,when='2026/01/02 12:35:56',payer_tail='5678')),[])
        self.assertEqual(duplicate_hint_conditions(dict(when=None,payer_tail=None,payee_tail='00123'),dict(when=None,payer_tail=None,payee_tail='00123')),[])
        self.assertEqual(duplicate_hint_conditions(dict(when='2026/01/02'),dict(when='2026/01/02')),[])
    def test_multiple_explicit_currency_and_fee_formats(self):
        for label in ('轉帳金額(元)：新臺幣','匯款金額(NTD)：NTD','付款金額：NT$'):
            r=parse_receipt('轉帳完成\n'+label+'12,345.00\n手續費金額(元)：NT$15\n交易日期2026/01/02下午1:02:03')
            self.assertEqual((r['amount'],r['fee'],r['when']),('12345.00','15.00','2026/01/02 13:02:03'))
        self.assertEqual(parse_receipt('轉帳已完成\nNT$12,345\n免收手續費')['fee'],'0.00')
    def test_am_pm_roc_weekday_and_equivalent_dates(self):
        for stamp,expected in (('115年01月02日下午12:03:04','2026/01/02 12:03:04'),
                               ('2026/01/02(五)上午12:03:04','2026/01/02 00:03:04'),
                               ('2026-01-02 1:03:04PM','2026/01/02 13:03:04')):
            r=parse_receipt('轉帳成功\n轉帳金額10\n交易日期'+stamp)
            self.assertEqual(r['when'],expected)
        both='轉帳成功\n轉帳金額5,000\n交易金額5000.00\n交易日期115/01/02下午1:03:04\n付款日期2026/01/02 13:03:04'
        self.assertEqual(parse_receipt(both)['amount'],'5000.00')
        self.assertEqual(parse_receipt(both)['when'],'2026/01/02 13:03:04')
        self.assertIsNone(parse_receipt(both+'\n交易日期2026/01/02 13:04:04')['when'])
        self.assertIsNone(parse_receipt('轉帳成功\n交易日期2026/01/02下午13:03:04')['when'])
    def test_english_receipt_labels_only_and_failure_rejected(self):
        raw='Transfer successful\nTransfer amount: TWD 1,234.50\nTransaction date: 2026-01-02 1:03:04 PM\nFrom account: 0000***1234\nTo account: 016\n00000000000123\nTransfer fee: TWD 0'
        r=parse_receipt(raw)
        self.assertEqual(r,dict(amount='1234.50',when='2026/01/02 13:03:04',payer_tail='1234',payee_tail='00123',bank='高雄銀行',fee='0.00'))
        self.assertIsNone(parse_receipt(raw.replace('successful','failed')))
        self.assertIsNone(parse_receipt(raw.replace('successful','scheduled')))
        self.assertIsNone(parse_receipt('Transfer successful\nAvailable amount: TWD 9999')['amount'])
    def test_account_label_variants_do_not_read_balance_or_sender_as_recipient(self):
        raw='交易成功\n轉帳金額100\n付款人帳戶0000***1234\n收款銀行高雄銀行\n收款人帳戶00000000000123\n扣款帳戶餘額999999\n手續費0'
        self.assertEqual(parse_receipt(raw)['payer_tail'],'1234')
        self.assertEqual(parse_receipt(raw)['payee_tail'],'00123')
        raw='交易成功\n轉帳金額100\n轉入對象016\n00000000000123\n自已帳號****5678\n手續費0'
        self.assertEqual(parse_receipt(raw)['payer_tail'],'5678')
        self.assertEqual(parse_receipt(raw)['payee_tail'],'00123')
    def test_conflicting_fees_or_currencies_are_not_guessed(self):
        self.assertIsNone(parse_receipt('轉帳成功\n轉帳金額100\n手續費0\n手續費15')['fee'])
        self.assertIsNone(parse_receipt('轉帳成功\n轉帳金額100\n免手續費\n手續費15')['fee'])
        self.assertIsNone(parse_receipt('轉帳成功\n轉帳金額USD100')['amount'])
        for status in ('匯款失敗','匯款處理中','轉帳未完成'):
            self.assertIsNone(parse_receipt(status+'\n交易明細\n匯款金額100'))
    def test_success_heading_currency_and_recipient_block(self):
        raw='已成功轉帳\n$30,267\n2026/01/02 12:34:56\n轉出帳號\n000000***1234\n轉入帳號\n016 高雄銀行\n00000000000123'
        r=parse_receipt(raw)
        self.assertEqual((r['amount'],r['when'],r['payer_tail'],r['payee_tail']),('30267.00','2026/01/02 12:34:56','1234','00123'))
        self.assertIsNone(parse_receipt(raw.replace('已成功轉帳','交易失敗')))
        self.assertIsNone(parse_receipt(raw+'\n轉帳金額 40000')['amount'])
    def test_recipient_and_own_account_labels(self):
        raw='交易成功\n2026-01-02 12:35:56\n轉帳金額 45,751\n轉入對象\n測試公司\n016 高雄銀行\n00000000000123\n自己帳號\n*******57037\n可用餘額 ****\n手續費 15'
        r=parse_receipt(raw)
        self.assertEqual((r['amount'],r['payer_tail'],r['payee_tail'],r['bank']),('45751.00','7037','00123','高雄銀行'))
    def test_bank_detail_without_success_heading_is_pending_metadata(self):
        raw='轉帳日期 2026/01/02\n轉入帳戶 016 高雄銀行 00000000000123\n轉帳金額 $9,151\n扣款帳戶 活期儲蓄存款 ******20982\n扣款帳戶餘額 ****\n手續費 $0\n跨行交易序號 008A8C2A6B\n收款行回覆戶名 測試公司'
        r=parse_receipt(raw)
        self.assertEqual((r['amount'],r['when'],r['payer_tail'],r['payee_tail']),('9151.00','2026/01/02','0982','00123'))
    def test_separate_recipient_bank_and_account_layout(self):
        raw = """轉帳成功
轉出帳號 000000008428
轉入銀行 016 高雄銀行
轉入帳號 000000037871
戶名 測試商店
別名
轉帳金額 905
交易序號 1151208TR00000000
轉帳日期 115/12/07 17:06:29
手續費 10
可用餘額 已自動隱藏"""
        self.assertEqual(parse_receipt(raw),dict(amount='905.00',when='2026/12/07 17:06:29',
                                                payer_tail='8428',bank='高雄銀行',payee_tail='37871',fee='10.00'))

    def test_single_transfer_amount_and_date_only(self):
        raw = """臺幣單筆轉帳
執行成功，交易成功。
付款日期：2026/12/13
付款帳號：000000002761
收款銀行：高雄銀行0160000
收款帳號：000000037871
金額：18,700
手續費：15.00
金資序號：6636351"""
        self.assertEqual(parse_receipt(raw), dict(amount='18700.00',when='2026/12/13',
            payer_tail='2761',bank='高雄銀行',payee_tail='37871',fee='15.00'))
        self.assertIsNone(parse_receipt(raw.replace('2026/12/13','2026/02/30'))['when'])
        self.assertIsNone(parse_receipt(raw+'\n付款日期：2026/12/14')['when'])
        self.assertIsNone(parse_receipt(raw+'\n金額：20,000')['amount'])

    def test_unlabelled_header_amount_requires_bank_account_layout(self):
        raw = """轉帳完成
36,200
高雄銀行
016-0000000037871
收款對象 測試商店
我的帳號 活期存款
822-****0081
可用餘額 ******
手續費 0
交易日期 2026/12/13 22:56:11"""
        self.assertEqual(parse_receipt(raw),dict(amount='36200.00',when='2026/12/13 22:56:11',
            payer_tail='0081',bank='高雄銀行',payee_tail='37871',fee='0.00'))
        self.assertIsNone(parse_receipt(raw.replace('高雄銀行\n016-0000000037871','可用餘額'))['amount'])

    def test_blurred_header_keeps_only_structurally_readable_fields(self):
        raw='36,200\nRaw\n016-0000000037871\nUnreadable labels'
        self.assertEqual(parse_receipt(raw),dict(amount='36200.00',when=None,
            payer_tail=None,bank='高雄銀行',payee_tail='37871',fee=None))
        for suffix in ('\n交易失敗','\n預約轉帳','\n匯款辨識｜待核對'):
            self.assertIsNone(parse_receipt(raw+suffix))
        self.assertIsNone(parse_receipt(raw.replace('016-','999-')))
        self.assertIsNone(parse_receipt(raw+'\n40,000\nRaw\n016-0000000037871'))
        image=io.BytesIO();Image.new('RGB',(300,500),'white').save(image,format='PNG')
        with patch('remittance.subprocess.run',side_effect=[SimpleNamespace(stdout=''),
                SimpleNamespace(stdout=''),SimpleNamespace(stdout=raw)]) as run:
            self.assertEqual(ocr_image(image.getvalue())['amount'],'36200.00')
            self.assertEqual(run.call_args.args[0][4],'chi_tra')
        with patch('remittance.subprocess.run',side_effect=[SimpleNamespace(stdout=raw),
                subprocess.TimeoutExpired('tesseract',8)]):
            self.assertEqual(ocr_image(image.getvalue())['amount'],'36200.00')

    def test_unrelated_amount_labels_are_not_transfer_amounts(self):
        for label in ('手續費金額','可用餘額','帳戶金額'):
            self.assertIsNone(parse_receipt('轉帳成功\n'+label+'：5000')['amount'])

    def test_incomplete_parse_retries_and_preserves_conflicts(self):
        image=io.BytesIO();Image.new('RGB',(300,500),'white').save(image,format='PNG')
        first='轉帳成功\\n交易日期 2026/01/02 12:34:56'
        with patch('remittance.subprocess.run',side_effect=[SimpleNamespace(stdout=first),SimpleNamespace(stdout=RAW)]) as run:
            self.assertEqual(ocr_image(image.getvalue()),parse_receipt(RAW))
            self.assertEqual(run.call_count,2)
        with patch('remittance.subprocess.run',side_effect=[SimpleNamespace(stdout=first+'\\n轉帳金額 6000'),SimpleNamespace(stdout=RAW)]):
            self.assertIsNone(ocr_image(image.getvalue())['amount'])

    def test_second_pass_timeout_preserves_first_partial_result(self):
        image=io.BytesIO();Image.new('RGB',(300,500),'white').save(image,format='PNG')
        first='轉帳成功\\n交易日期 2026/01/02 12:34:56'
        with patch('remittance.subprocess.run',side_effect=[SimpleNamespace(stdout=first),subprocess.TimeoutExpired('tesseract',8)]):
            self.assertEqual(ocr_image(image.getvalue()),parse_receipt(first))

    def test_bank_fields_not_fee_or_balance(self):
        r=parse_receipt(RAW)
        self.assertEqual(r,dict(amount='5000.00',when='2026/01/02 12:34:56',
                               payer_tail='1234',bank='永豐商業銀行',payee_tail='00123',fee='15.00'))
        self.assertNotIn('00000000000123',str(r))
    def test_payment_layout_with_recipient_section(self):
        raw = """單筆轉帳
交易成功
付款金額 TWD 8,000
付款日期 2026/01/02 12:34:56
付款帳號 000****1234
手續費 TWD 15
收款資訊
收款銀行代碼 008 華南銀行
收款帳號 00000000000123
收款人戶名 測試商店
"""
        r=parse_receipt(raw)
        self.assertEqual(r['amount'],'8000.00')
        self.assertEqual(r['payee_tail'],'00123')
        self.assertEqual(r['payer_tail'],'1234')
        self.assertEqual(r['bank'],'華南銀行')
        self.assertEqual(r['fee'],'15.00')
    def test_ocr_retries_compact_layout(self):
        image=io.BytesIO();Image.new('RGB',(300,500),'white').save(image,format='PNG')
        with patch('remittance.subprocess.run',side_effect=[SimpleNamespace(stdout=''),SimpleNamespace(stdout=RAW)]) as run:
            self.assertEqual(ocr_image(image.getvalue())['amount'],'5000.00')
            self.assertEqual(run.call_count,2)
            self.assertEqual(run.call_args.args[0][-1],'6')
    def test_roc_and_full_width(self):
        r=parse_receipt(RAW.replace('2026/01/02','115年01月02日').replace('5,000','５，０００'))
        self.assertEqual(r['when'],'2026/01/02 12:34:56');self.assertEqual(r['amount'],'5000.00')
    def test_unknown_or_multiple_amounts_never_guessed(self):
        self.assertIsNone(parse_receipt(RAW+'轉帳金額 $200')['amount'])
        self.assertEqual(parse_receipt(RAW.replace('轉帳金額','金額'))['amount'],'5000.00')
    def test_invalid_date_stays_unknown(self):
        self.assertIsNone(parse_receipt(RAW.replace('01/02','02/30'))['when'])
    def test_no_bank_details_is_not_zero(self):
        r=parse_receipt('轉帳成功\n轉帳金額 50')
        self.assertEqual(r['amount'],'50.00');self.assertIsNone(r['payee_tail']);self.assertIsNone(r['fee'])
    def test_ordinary_photo_and_bot_screenshot_ignored(self):
        for t in ('我的午餐700元','轉帳失敗\n轉帳金額700','匯款辨識｜待核對\n'+RAW):
            self.assertIsNone(parse_receipt(t))
    def test_ocr_cleans_temp_image_and_limits_work(self):
        image=io.BytesIO();Image.new('RGB',(300,500),'white').save(image,format='PNG')
        with patch('remittance.subprocess.run',return_value=SimpleNamespace(stdout=RAW)) as run:
            self.assertEqual(ocr_image(image.getvalue())['amount'],'5000.00')
            self.assertEqual(run.call_args.kwargs['timeout'],18)
            self.assertIn('chi_tra+eng',run.call_args.args[0])
            from pathlib import Path
            self.assertFalse(Path(run.call_args.args[0][1]).exists())
    def test_ocr_timeout_or_invalid_image_never_credits(self):
        image=io.BytesIO();Image.new('RGB',(10,10)).save(image,format='PNG')
        with patch('remittance.subprocess.run',side_effect=subprocess.TimeoutExpired('tesseract',18)):
            with self.assertRaises(CreditError):ocr_image(image.getvalue())
        with self.assertRaises(CreditError):ocr_image(b'not-an-image')
    def test_arbitrary_message_url_rejected(self):
        with self.assertRaises(CreditError):download_image('https://attacker.example','TOKEN')
    def test_pending_text_cannot_claim_bank_settlement(self):
        r=dict(parse_receipt(RAW),reference='R'+'A'*16,state=KINDS[0])
        t=receipt_text(r);self.assertIn('不會自動加帳',t);self.assertIn('/匯款入帳',t)


class ReceiptRoutingTests(unittest.TestCase):
    def setUp(self):
        self.event=SimpleNamespace(message=SimpleNamespace(id='1234',text='/匯款查詢'))
        self.ns=dict(get_context_id=Mock(return_value='group:C'+'a'*32),get_operator=Mock(return_value='U'+'b'*32),
                     is_admin=Mock(return_value=False),reply=Mock(),CHANNEL_ACCESS_TOKEN='FAKE')
        self.service=Mock();self.service.allowed.return_value=True;self.service.recent.return_value=[]
        self.patch=patch('remittance.service_for',return_value=self.service);self.patch.start();self.addCleanup(self.patch.stop)
    def test_unbound_and_other_customer_images_not_downloaded(self):
        self.service.allowed.return_value=False
        with patch('remittance.download_image') as download:
            handle_image(self.event,self.ns);download.assert_not_called()
        self.ns['reply'].assert_not_called()
    def test_receipt_creates_pending_only_not_review(self):
        r=dict(parse_receipt(RAW),reference='R'+'A'*16,state=KINDS[0]);self.service.save.return_value=r
        with patch('remittance.download_image',return_value=b'fake'),patch('remittance.ocr_image',return_value=parse_receipt(RAW)),patch('remittance.sync_receipts'):
            handle_image(self.event,self.ns)
        self.service.review.assert_not_called();self.assertIn('尚未核對',self.ns['reply'].call_args.args[1])
    def test_unrecognized_image_replies_without_writing(self):
        with patch('remittance.download_image',return_value=b'fake'),patch('remittance.ocr_image',return_value=None):
            handle_image(self.event,self.ns)
        self.service.save.assert_not_called()
        self.service.review.assert_not_called()
        self.assertIn('未加帳',self.ns['reply'].call_args.args[1])
    def test_duplicate_other_group_does_not_leak_reference(self):
        self.service.save.return_value=dict(duplicate=True,reference=None)
        with patch('remittance.download_image',return_value=b'fake'),patch('remittance.ocr_image',return_value=parse_receipt(RAW)):
            handle_image(self.event,self.ns)
        self.assertNotIn('原編號',self.ns['reply'].call_args.args[1]);self.service.review.assert_not_called()
    def test_webhook_replay_retries_sheet_not_ocr(self):
        r=dict(parse_receipt(RAW),reference='R'+'A'*16,state=KINDS[0]);self.service.recent.return_value=[r]
        with patch('remittance.download_image') as download,patch('remittance.sync_receipts') as sync:
            handle_image(self.event,self.ns);download.assert_not_called();sync.assert_called_once()
    def test_query_does_not_review(self):
        with patch('remittance.sync_receipts'):self.assertTrue(handle_text(self.event,self.ns))
        self.service.review.assert_not_called()
    def test_non_admin_identity_passed_to_service_not_promoted(self):
        self.event.message.text='/匯款入帳 R'+'A'*16+' 5000'
        self.service.review.side_effect=CreditError('只有管理員')
        self.assertTrue(handle_text(self.event,self.ns));self.assertFalse(self.service.review.call_args.args[3])
    def test_sheet_failure_does_not_erase_pending(self):
        ns=dict(spreadsheet=Mock());ns['spreadsheet'].worksheet.side_effect=RuntimeError('FAKE')
        self.assertFalse(sync_receipts([], 'group:FAKE', ns))
    def test_sheet_preserves_account_tail_leading_zero_and_idempotence(self):
        sheet=Mock();sheet.col_values.return_value=['編號','R'+'A'*16]
        ns=dict(spreadsheet=Mock());ns['spreadsheet'].worksheet.return_value=sheet
        r=dict(parse_receipt(RAW),reference='R'+'A'*16,state=KINDS[0],payee_tail='00123')
        self.assertTrue(sync_receipts([r],'group:FAKE',ns));sheet.append_row.assert_not_called()
        self.assertEqual(sheet.update.call_args.kwargs['value_input_option'],'RAW')
        self.assertEqual(sheet.update.call_args.kwargs['values'][0][6],'00123')

