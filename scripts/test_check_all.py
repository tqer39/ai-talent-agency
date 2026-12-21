"""scripts/check-all の結果の欄と終了コードを、偽物の確かめで確かめる。"""

import contextlib
import importlib.machinery
import importlib.util
import io
from pathlib import Path
import sys
import unittest
from unittest import mock

PATH = str(Path(__file__).resolve().parent / "check-all")
loader = importlib.machinery.SourceFileLoader("check_all", PATH)
check_all = importlib.util.module_from_spec(importlib.util.spec_from_loader("check_all", loader))
loader.exec_module(check_all)


def fake(code, stdout="", stderr="", before=""):
    return [sys.executable, "-c", f"import sys; {before}print({stdout!r}); "
            f"print({stderr!r}, file=sys.stderr); sys.exit({code})"]


class CheckAllTest(unittest.TestCase):
    def run_main(self, checks):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(check_all, "CHECKS", checks), \
                mock.patch.object(sys, "argv", ["check-all"]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = check_all.main()
        return code, out.getvalue(), err.getvalue()

    def test_all_success_prints_markdown_and_exits_zero(self):
        code, out, err = self.run_main([
            ("ledger/check", fake(0, "食い違いはありません。")),
            ("python3 -m unittest discover -s x", fake(0, "", "Ran 3 tests\n\nOK (skipped=1)")),
        ])
        self.assertEqual(0, code)
        self.assertIn("- `ledger/check`: 成功。食い違いはありません。", out)
        self.assertIn("- `python3 -m unittest discover -s x`: 成功。3 件（うち飛ばした 1 件）", out)
        self.assertEqual("", err)

    def test_failure_runs_the_rest_exits_one_and_keeps_details_out_of_markdown(self):
        code, out, err = self.run_main([
            ("first", fake(1, "詳しい出力")),
            # 標準入力を読む確かめがあっても、待ち続けずに次へ進む。
            ("second", fake(0, "通った", before="sys.stdin.read(); ")),
        ])
        self.assertEqual(1, code)
        self.assertIn("- `first`: **失敗**（終了コード 1）", out)
        self.assertIn("- `second`: 成功。通った", out)
        self.assertNotIn("詳しい出力", out)
        self.assertIn("詳しい出力", err)

    def test_arguments_are_rejected(self):
        with mock.patch.object(sys, "argv", ["check-all", "--skip"]), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(1, check_all.main())


if __name__ == "__main__":
    unittest.main()
