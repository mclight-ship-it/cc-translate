"""Synthetic, display-string-only checks. No provider, GUI or application imports."""

from dataclasses import FrozenInstanceError
import time
import unittest

from cc_translation_checks import CheckResult, Issue, check_translation


def span(text, token):
    start = text.index(token)
    return start, start + len(token)


class TranslationChecksTests(unittest.TestCase):
    def assert_both(self, a, b, expected):
        for source, target in ((a, b), (b, a)):
            with self.subTest(source=source, target=target):
                self.assertEqual(check_translation(source, target), expected)

    def test_payment_example(self):
        source = "Pay USD 1,250 by 09:30. Include {order_id} in the note."
        target = "请在 9:30 前支付 1,520 美元。请在备注中注明订单号。"
        self.assertEqual(check_translation(source, target), CheckResult((
            Issue("amount", (4, 13), (12, 20)),
            Issue("placeholder", (32, 42), None),
        ), skipped=False, checked=True))
        self.assertEqual(check_translation(target, source), CheckResult((
            Issue("amount", (12, 20), (4, 13)),
            Issue("placeholder", None, (32, 42)),
        ), skipped=False, checked=True))
        self.assert_both(source, "请在 9:30 前支付 1250 美元。请在备注中注明{order_id}。",
                         CheckResult((), skipped=False, checked=True))

    def test_no_evidence_and_frozen_results(self):
        for pair in (("", ""), ("Nothing to compare.", "没有可比较的内容。"), ("   ", "   ")):
            self.assertEqual(check_translation(*pair), CheckResult((), skipped=False, checked=False))
        result = check_translation("-5", "5")
        self.assertIsInstance(result.issues, tuple)
        with self.assertRaises(FrozenInstanceError):
            result.checked = False
        with self.assertRaises(FrozenInstanceError):
            result.issues[0].kind = "time"

    def test_single_discrepancies_highlight_original_code_points_both_ways(self):
        cases = (
            ("number", "a\u0301 📈 −5.", "−5", "📦值为５。", "５"),
            ("number", "Count: -5", "-5", "数量：5", "5"),
            ("number", "Value +8.5", "+8.5", "数值－８．５", "－８．５"),
            ("number", "9007199254740992.01", "9007199254740992.01",
             "9007199254740992.02", "9007199254740992.02"),
            ("amount", "🧾 Pay USD -1,234.50.", "USD -1,234.50",
             "👩‍💻支付−1,324.50 美元。", "−1,324.50 美元"),
            ("amount", "-$3.45", "-$3.45", "3.45美元", "3.45美元"),
            ("amount", "Fee: RMB 123.50", "RMB 123.50", "收费人民币123.05元", "人民币123.05元"),
            ("percent", "Save 15%!", "15%", "折扣为１．５％。", "１．５％"),
            ("percent", "Rate: -15 percent", "-15 percent", "百分之15", "百分之15"),
            ("time", "Arrive by 09:30.", "09:30", "🕘请在9：03前到达。", "9：03"),
            ("time", "At 7:15:10", "7:15:10", "时间为07:15:01", "07:15:01"),
            ("unit", "Weight: 3 kg.", "3 kg", "净重30千克。", "30千克"),
            ("unit", "🚛 20 km", "20 km", "路程为2 公里", "2 公里"),
            ("placeholder", "Hi ${Name}!", "${Name}", "你好，${name}！", "${name}"),
        )
        for kind, a, x, b, y in cases:
            for source, old, target, new in ((a, x, b, y), (b, y, a, x)):
                with self.subTest(source=source, target=target):
                    issue = Issue(kind, span(source, old), span(target, new))
                    self.assertEqual(check_translation(source, target),
                                     CheckResult((issue,), skipped=False, checked=True))

    def test_equivalent_notations_and_aliases(self):
        for a, b in (
                ("1,250", "1250"), (".25", "0.2500"), ("09:30", "9:30"),
                ("09:30:00", "９：３０"), ("5 kg", "5 千克"), ("5 kilograms", "5公斤"),
                ("-US$1,250.50", "−１，２５０．５美元"), ("USD 5 USD 6", "6美元、5美元"),
                ("CNY 12.50", "人民币12.5元"), ("￥50", "50 元"), ("99.9 euros", "€99.90"),
                ("£25", "25英镑"), ("10 JPY", "10日元"), ("HK$12", "12港币"),
                ("0.75 per cent", "百分之0.75"), ("15 %", "１５％"),
                ("−5 °C", "-5摄氏度"), ("2.5 litres", "2.50升"), ("200 ml", "200 毫升"),
                ("3 hours", "3小时"), ("20 minutes", "20 分钟"), ("100 ms", "100毫秒"),
                ("32 GB", "32吉字节"), ("1.5 metres", "1.50米"), ("80 km/h", "80公里/小时")):
            self.assert_both(a, b, CheckResult((), skipped=False, checked=True))

    def test_order_does_not_matter_and_types_do_not_cancel_each_other(self):
        self.assert_both("5 kg, 12%, {id}, $50 by 9:30; 5 kg",
                         "请在09:30前付50美元，5千克和5公斤，{id}，12%。",
                         CheckResult((), skipped=False, checked=True))
        source, target = "10% off 5 kg.", "折扣5%，重10公斤。"
        self.assertEqual(check_translation(source, target).issues, (
            Issue("percent", span(source, "10%"), span(target, "5%")),
            Issue("unit", span(source, "5 kg"), span(target, "10公斤")),
        ))

    def test_placeholder_grammar_and_repeated_occurrences(self):
        for name in ("{id}", "{0}", "{price:.2f}", "${user}", "{{ name }}",
                     "%s", "%d", "%1$s", "%02d", "%(count)d", "%1"):
            with self.subTest(name=name):
                twice, once = f"📋 {name} {name}", f"编号：{name}"
                last = (twice.rindex(name), len(twice))
                self.assertEqual(check_translation(twice, once), CheckResult(
                    (Issue("placeholder", last, None),), skipped=False, checked=True))
                self.assertEqual(check_translation(once, twice), CheckResult(
                    (Issue("placeholder", None, last),), skipped=False, checked=True))
        self.assertEqual(check_translation("{id}{id}{id}", "{id}").issues, (
            Issue("placeholder", (4, 8), None), Issue("placeholder", (8, 12), None)))
        self.assert_both("{{n}} {id} %s", "%s {id} {{n}}", CheckResult((), False, True))

    def test_cancel_repeated_equal_values_before_pairing(self):
        self.assertEqual(check_translation("15% 15% 7%", "7% 1.5% 15%"), CheckResult(
            (Issue("percent", (4, 7), (3, 7)),), skipped=False, checked=True))
        self.assert_both("5 kg, 5 kg", "5公斤", CheckResult((), skipped=True, checked=True))
        self.assert_both("3, 4 and 5", "5 和 7 以及 8", CheckResult((), skipped=True, checked=True))

    def test_do_not_invent_pairs_or_infer_missing_numbers(self):
        for a, b in (
                ("3 and 4", "5和6"), ("$3, $4", "5美元和6美元"),
                ("{a} {b}", "{c} {d}"), ("{a} {b}", "{c}"),
                ("2 kg and 5 kg", "7公斤"), ("50%", "0.5"), ("10", ""),
                ("2 items for $100.", "共计100。"), ("Five kg and 2 kg", "5公斤和二千克"),
                ("2 for 3 dollars", "两件共3"), ("4 and 6", "数量为十")):
            self.assert_both(a, b, CheckResult((), skipped=True, checked=False))

    def test_excluded_formats_and_conversions_are_not_errors(self):
        for a, b in (
                ("1. First\n2) Second", "3、甲\n（4）乙"), ("Step 4, page 7", "第2步，第3页"),
                ("03/04/2025", "2025年4月3日"), ("2025-11-03", "2025.03.11"),
                ("Dec 10, 2025", "11 December 2026"), ("01.02", "02.01"),
                ("24:61", "23:12"), ("15:30", "下午3:30"), ("8:00 PM", "20:00"),
                ("`x = 2; {id}`", "`x = 3; {new}`"), ("```py\nprice = 10\n```", "```price = 20```"),
                ("https://example.invalid/{key}/44?t=5", "www.example.invalid/45?t=6"),
                ("v1.2.3 and SKU-55", "v2.2.3 和 SKU-66"),
                ("1.250,50 €", "€1,250.50"), ("1\u202f250,50", "1,250.5"), ("1.250", "1,250"),
                ("5 kg", "五千克"), ("15%", "百分之十五"), ("3 items", "三件"),
                ("1.5 million", "150万"), ("USD 20,000", "2万美元"), ("($5)", "-5美元"),
                ("5 kg", "11 磅"), ("2 hours", "120分钟"), ("0 °C", "32℉"),
                ("8 Mb", "1 MB"), ("USD 10", "70 元"), ("€1.50", "$1.60")):
            self.assert_both(a, b, CheckResult((), skipped=True, checked=False))

    def test_partial_coverage_preserves_independent_checks(self):
        self.assert_both("On 2025-10-12 at 09:30", "10月12日 9:30",
                         CheckResult((), skipped=True, checked=True))
        source = "USD 5, USD 7 and 15%. See https://example.invalid/{order}/13"
        target = "6美元、8美元和1.5%。"
        issue = Issue("percent", span(source, "15%"), span(target, "1.5%"))
        self.assertEqual(check_translation(source, target), CheckResult((issue,), True, True))

    def test_caller_mask_preserves_offsets(self):
        old, new = "📦 x=15; ", "👋 abc=5; "
        source = " " * len(old) + "Weight 3 kg"
        target = " " * len(new) + "重量为30公斤"
        issue, = check_translation(source, target).issues
        self.assertEqual((old + "Weight 3 kg")[slice(*issue.source_span)], "3 kg")
        self.assertEqual((new + "重量为30公斤")[slice(*issue.target_span)], "30公斤")

    def test_pathological_20k_inputs_and_no_truncation(self):
        start = time.process_time()
        for text in ("9" * 20000, "1," * 10000, "{" * 20000, "a-a." * 5000, "5 " * 10000):
            self.assertEqual(check_translation(text, text).issues, ())
        self.assertEqual(check_translation("9" * 20000, "8" * 20000),
                         CheckResult((), skipped=True, checked=False))
        self.assertEqual(check_translation("{id}" * 5000, "{id}" * 4999).issues,
                         (Issue("placeholder", (19996, 20000), None),))
        self.assertEqual(check_translation("📦" * 19997 + "15%", "字" * 19996 + "1.5%").issues,
                         (Issue("percent", (19997, 20000), (19996, 20000)),))
        # Generous regression guard for catastrophic regex retries / quadratic matching.
        self.assertLess(time.process_time() - start, 4.0)


if __name__ == "__main__":
    unittest.main()
