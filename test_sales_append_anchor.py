"""Exercise the real append helper without importing the network-enabled app."""
import ast
import re
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

class SalesAppendAnchorTests(unittest.TestCase):
    def helper(self):
        tree=ast.parse(Path(__file__).with_name('app.py').read_text())
        fn=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='append_colored_stock_batch')
        ns={'re':re,'datetime':datetime}
        exec(compile(ast.Module(body=[fn],type_ignores=[]),'append_helper','exec'),ns)
        return ns[fn.name]
    def sheet(self, updated):
        ws=Mock(title='Sales',id=123)
        ws.append_rows.return_value={'updates':{'updatedRange':updated}}
        ws.insert_rows.return_value={'updatedRange':updated}
        ws.update.return_value={'updatedRange':updated}
        ws.row_count=500
        ws.get.return_value=[['header']]+[['old']]*464
        ws.spreadsheet.fetch_sheet_metadata.return_value={'sheets':[]}
        return ws
    def test_sales_append_ignores_formula_and_side_tables(self):
        ws=self.sheet("'Sales'!A466:K466")
        rows=[['2026/01/02','Test',1,'','','','','MY1000','TX_FAKE','pending','']]
        self.helper()(ws,rows,value_input_option='USER_ENTERED',daily=True)
        ws.append_rows.assert_not_called()
        ws.insert_rows.assert_not_called()
        ws.get.assert_called_once_with('A:K')
        ws.update.assert_called_once_with(range_name='A466:K466', values=rows, value_input_option='USER_ENTERED')
    def test_unexpected_offset_is_not_acknowledged_as_aligned(self):
        ws=self.sheet("'Sales'!H466:R466")
        with self.assertRaises(ValueError):self.helper()(ws,[[1]*11])
        ws.spreadsheet.batch_update.assert_not_called()
    def test_existing_stock_insertion_still_uses_explicit_row(self):
        ws=self.sheet("'Stock'!A2:K2")
        self.helper()(ws,[[1]*11],insert_at=2)
        ws.append_rows.assert_not_called()
        self.assertEqual(ws.insert_rows.call_args.kwargs['row'],2)

    def test_sales_preserves_sparse_manual_cells_and_grows_capacity(self):
        ws=self.sheet("'Sales'!A4:K5")
        ws.get.return_value=[['header'],['old'],['','','manual note']]
        ws.row_count=4
        self.helper()(ws,[[1]*11,[2]*11],daily=True)
        ws.add_rows.assert_called_once_with(1)
        self.assertEqual(ws.update.call_args.kwargs['range_name'],'A4:K5')

    def test_failed_explicit_write_does_not_fall_back_to_append(self):
        ws=self.sheet("'Sales'!A466:K466")
        ws.update.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):self.helper()(ws,[[1]*11],daily=True)
        ws.append_rows.assert_not_called()
        ws.insert_rows.assert_not_called()
