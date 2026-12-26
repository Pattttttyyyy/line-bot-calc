import unittest
from unittest.mock import MagicMock
from reserved_inventory import (sale_stock_status, sale_reservation_note,
    undo_reserved_ids, insufficient_stock_message, select_sale_stock, NOTE_PREFIX)


class ReservedInventoryTests(unittest.TestCase):
    def test_exact_customer_aliases_and_shell_products_only(self):
        for customer in ('飛', '飛飛', ' 飛飛 '):
            for code in ('貝500','貝1000','貝1490','貝2990'):
                self.assertEqual(sale_stock_status(customer,code),'reserved_feifei')
        for customer in ('飛飛其他', '培', '', None):
            self.assertEqual(sale_stock_status(customer,'貝1000'),'available')
        self.assertEqual(sale_stock_status('飛','MY1000'),'available')

    def test_parameterized_pool_lock_and_duplicate_line_exclusion(self):
        cur=MagicMock();cur.fetchall.return_value=[dict(id=2,serial='FAKE')]
        rows,status=select_sale_stock(cur,dict(id=4,code='貝2990'),'飛',1,[1])
        query,args=cur.execute.call_args.args
        self.assertIn('FOR UPDATE SKIP LOCKED',query)
        self.assertIn('issue_priority DESC, id',query)
        self.assertEqual(args,(4,'reserved_feifei',[1],1))
        self.assertEqual(rows,[dict(id=2,serial='FAKE')])

    def test_mixed_order_note_only_tracks_reserved_card_ids(self):
        items=[dict(product=dict(code='貝1000'),rows=[dict(id=7,serial='SECRET')]),
               dict(product=dict(code='MY1000'),rows=[dict(id=8,serial='SECRET2')])]
        note=sale_reservation_note(items,'飛')
        self.assertEqual(undo_reserved_ids(note,[7,8]),[7])
        self.assertNotIn('SECRET',note)
        self.assertIsNone(sale_reservation_note(items,'培'))

    def test_historical_sales_return_to_public_pool(self):
        for note in (None,'','historical manual note'):
            self.assertEqual(undo_reserved_ids(note,[1]),[])

    def test_invalid_origin_fails_closed(self):
        for payload in ('null','{}','[]','[true]','[0]','[1,1]','[2]','broken'):
            with self.subTest(payload=payload),self.assertRaises(ValueError):
                undo_reserved_ids(NOTE_PREFIX+payload,[1])

    def test_over_quota_message_explains_no_fallback_or_sale(self):
        msg=insufficient_stock_message(dict(product=dict(code='貝2990'),requested=140,
            available=135,stock_status='reserved_feifei'))
        for expected in ('飛飛保留庫存','135','確認價格','整筆沒有出庫'):
            self.assertIn(expected,msg)


if __name__=='__main__':
    unittest.main()
