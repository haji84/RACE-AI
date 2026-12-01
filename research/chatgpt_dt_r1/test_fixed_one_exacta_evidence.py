"""The optional exacta audit needs a labelled market and a verified receipt."""
from hashlib import sha256
import json
import unittest

from race_ai import keirin_official_exacta_evidence as evidence


FIELD = "RT2HaraiGakuDispItemSubData"
OTHER = "RF2HaraiGakuDispItemSubData"


def source(payment, markup="", *, unit=True):
    data = dict(resultCd=0, haraiGakuDispFlg=True, haraiGakuSubData=dict(APartReturnDispFlg=False, **payment))
    raw = ("<html><head><script>var jsonData = {};jsonData['SJ0326'] = "
           + json.dumps(data) + ";</script></head><body>" + markup + "</body></html>").encode()
    final = dict(source_sha256=sha256(raw).hexdigest(), status="FINAL_NORMAL", refund_status="NONE",
                 winning_triples=[[1, 2, 3]], starters=[{"car": c} for c in (1, 2, 3)],
                 monetary_comparison_eligible=unit,
                 payout_unit_state="OFFICIAL_GUIDE_VERIFIED_100_YEN" if unit else "SOURCE_UNIT_UNVERIFIED",
                 payout_unit_evidence={"verified_payout_basis_yen": 100} if unit else None)
    return raw, final


def paid(pair="1-2", yen="1,280", display=True):
    return [dict(kumiBan=pair, haraiGaku=yen, kumiDispFlg=display)]


def table(field=FIELD, title="２車単"):
    return (f'<table><caption>{title}</caption>'
            f'<tbody data-model="jsonData.SJ0326.haraiGakuSubData.{field}"></tbody></table>')


class OfficialExactaEvidenceTests(unittest.TestCase):
    def test_same_source_typed_exacta_display_and_winning_pair(self):
        raw, final = source({FIELD: paid(), OTHER: paid(yen="200")}, table() + table(OTHER, "二車複"))
        result = evidence.observe(raw, final)
        self.assertEqual(result["state"], "VERIFIED_EXACTA_PAYMENT")
        self.assertEqual(result["payouts_100yen"], {(1, 2): 1280})
        self.assertEqual(result["fields"][FIELD]["labelled_exacta"], 1)
        self.assertEqual(result["fields"][OTHER]["labelled_exacta"], 0)

    def test_naming_and_matching_order_alone_do_not_verify_the_market(self):
        raw, final = source({FIELD: paid(), OTHER: paid()}, table(OTHER, "二車複"))
        result = evidence.observe(raw, final)
        self.assertEqual(result["state"], "HOLD_EXACTA_MARKET_LABEL")
        self.assertEqual(result["fields"][FIELD]["matches_first_second"], 1)
        self.assertNotIn("payouts_100yen", result)

    def test_order_and_unit_and_raw_fingerprint_fail_closed(self):
        for items, unit, mutate_hash, state in (
            (paid("2-1"), True, False, "HOLD_EXACTA_ORDER_MISMATCH"),
            (paid(display=False), True, False, "HOLD_EXACTA_INVALID_PAYOUT"),
            (paid(), False, False, "HOLD_EXACTA_UNIT_UNVERIFIED"),
            (paid(), True, True, "HOLD_EXACTA_RESULT_SOURCE_UNVERIFIED"),
        ):
            with self.subTest(state=state):
                raw, final = source({FIELD: items}, table(), unit=unit)
                if mutate_hash:
                    final["source_sha256"] = "0" * 64
                result = evidence.observe(raw, final)
                self.assertEqual(result["state"], state)
                self.assertNotIn("payouts_100yen", result)

    def test_market_ambiguity_and_missing_field_never_price(self):
        raw, final = source({FIELD: paid(), OTHER: paid()}, table() + table(OTHER))
        self.assertEqual(evidence.observe(raw, final)["state"], "HOLD_EXACTA_MARKET_LABEL")
        raw, final = source({}, table())
        self.assertEqual(evidence.observe(raw, final)["state"], "HOLD_EXACTA_FIELD_MISSING")

    def test_table_binding_rejects_conflicting_nested_or_hidden_labels(self):
        for markup in (
            f'<table><caption>2車単</caption><tr><th>2車複</th>'
            f'<td data-model="jsonData.SJ0326.haraiGakuSubData.{FIELD}"></td></tr></table>',
            f'<table><caption>2車単</caption><tr><td>{table(FIELD, "2車複")}</td></tr></table>',
            f'<div hidden>{table()}</div>',
            f'<template>{table()}</template>',
            f'<noscript>{table()}</noscript>',
            table(FIELD) + table(FIELD),
            f'<table><caption>2車単</caption><tr><td title="{FIELD}"></td></tr></table>',
            f'<table><caption>2車単</caption><tbody data-model="{FIELD}"></tbody></table>',
            f'<table><caption>2車単</caption><tbody data-bind="visible: unrelated.{FIELD}"></tbody></table>',
            f'<table><caption>2車単</caption><tbody ng-repeat="r in other.haraiGakuSubData.{FIELD}"></tbody></table>',
        ):
            with self.subTest(markup=markup):
                raw, final = source({FIELD: paid()}, markup)
                result = evidence.observe(raw, final)
                self.assertEqual(result['state'], 'HOLD_EXACTA_MARKET_LABEL')
                self.assertNotIn('payouts_100yen', result)
