"""Read two-car payout evidence from an already authenticated official SP result."""

from collections import Counter
from hashlib import sha256
import re
from unicodedata import normalize

from . import keirin_official_form_history as form
from . import keirin_official_public_source as official
from . import keirin_official_schedule as html
from . import keirin_official_sp_receipt as receipt


FIELD_NAME = re.compile(r'R[A-Z0-9]{1,8}HaraiGakuDispItemSubData')
_REFERENCE = re.compile(r'(?<![A-Za-z0-9_$])(' + FIELD_NAME.pattern + r')(?![A-Za-z0-9_$])')
_PAYMENT_ADDRESS = r'''jsonData(?:\['SJ0326'\]|\["SJ0326"\]|\.SJ0326)\.haraiGakuSubData\.(''' + FIELD_NAME.pattern + ')'
_LIST_BINDINGS = {
    'data-model': re.compile(_PAYMENT_ADDRESS),
    'data-bind': re.compile(r'foreach:\s*' + _PAYMENT_ADDRESS),
    'ng-repeat': re.compile(r'[A-Za-z_$][\w$]*\s+in\s+' + _PAYMENT_ADDRESS),
    'v-for': re.compile(r'[A-Za-z_$][\w$]*\s+in\s+' + _PAYMENT_ADDRESS),
}
_LABEL = re.compile(r'([23](?:車|枠|連)(?:単|複)|ワイド|単勝|複勝)(?:式)?')
_HIDDEN_STYLE = re.compile(r'(?:^|;)(?:display:none|visibility:hidden)(?:!important)?(?:;|$)')
_DIGITS = str.maketrans('二三', '23')
STATES = frozenset({
    'VERIFIED_EXACTA_PAYMENT', 'HOLD_EXACTA_RESULT_SOURCE_UNVERIFIED', 'HOLD_EXACTA_FIELD_MISSING',
    'HOLD_EXACTA_MARKET_LABEL', 'HOLD_EXACTA_INVALID_PAYOUT', 'HOLD_EXACTA_ORDER_MISMATCH',
    'HOLD_EXACTA_UNIT_UNVERIFIED',
})


def _visible(node):
    while node is not None:
        if (node.tag in ('template', 'noscript', 'script') or 'hidden' in node.attrs
                or html._attribute(node, 'aria-hidden').strip().lower() == 'true'
                or _HIDDEN_STYLE.search(''.join(html._attribute(node, 'style').lower().split()))):
            return False
        node = node.parent
    return True


def _table_members(table):
    for child in table.children:
        if child.tag != 'table' and _visible(child):
            yield child
            yield from _table_members(child)


def _market_label(node):
    if node.tag not in ('caption', 'th', 'td') or not node.closed:
        return None
    if any(child.tag in ('table', 'script', 'template') or not _visible(child) for child in html._descendants(node)):
        return None
    text = ''.join(normalize('NFKC', html._text(node)).translate(_DIGITS).split())
    matched = _LABEL.fullmatch(text)
    return matched[1] if matched else None


def _labelled_pairs(document):
    bindings = Counter()
    for table in document.nodes:
        if table.tag != 'table' or not table.closed or not _visible(table):
            continue
        members = [table, *_table_members(table)]
        labels = {label for node in members if (label := _market_label(node)) is not None}
        if labels != {'2車単'}:
            continue
        expressions = [(pattern, html._attribute(node, attr).strip()) for node in members if node.closed
                       for attr, pattern in _LIST_BINDINGS.items() if attr in node.attrs]
        references = {key for _, expression in expressions for key in _REFERENCE.findall(expression)}
        verified = {match[1] for pattern, expression in expressions if (match := pattern.fullmatch(expression))}
        if len(verified) == 1 and references == verified:
            bindings.update(verified)
    return bindings


def _pair(rows, cars):
    if type(rows) is not list or len(rows) != 1 or type(rows[0]) is not dict:
        return None
    value = rows[0].get('kumiBan')
    if type(value) is not str or not re.fullmatch(r'[1-9]-[1-9]', value):
        return None
    first, second = int(value[0]), int(value[2])
    return (first, second) if first != second and {first, second} <= cars else None


def observe(raw, final):
    """Return schema counters and an optional in-memory exacta payout for a replayed result."""
    fields = {}

    def hold(reason):
        return dict(state='HOLD_EXACTA_' + reason, fields=fields)

    if (type(raw) is not bytes or not 0 < len(raw) <= html.MAX_HTML_BYTES or type(final) is not dict
            or sha256(raw).hexdigest() != final.get('source_sha256')
            or final.get('status') != 'FINAL_NORMAL' or final.get('refund_status') != 'NONE'):
        return hold('RESULT_SOURCE_UNVERIFIED')
    triples = final.get('winning_triples')
    starters = final.get('starters')
    if (type(triples) is not list or len(triples) != 1 or type(triples[0]) is not list
            or len(triples[0]) != 3 or any(type(c) is not int for c in triples[0]) or len(set(triples[0])) != 3
            or type(starters) is not list or any(type(row) is not dict or type(row.get('car')) is not int
                                                for row in starters)):
        return hold('RESULT_SOURCE_UNVERIFIED')
    cars = {row['car'] for row in starters}
    if len(cars) != len(starters) or not cars <= set(range(1, 10)) or not set(triples[0]) <= cars:
        return hold('RESULT_SOURCE_UNVERIFIED')
    winning = tuple(triples[0][:2])
    try:
        document = form._document(raw)
        data = receipt._embedded(document).get('SJ0326', {})
    except (ValueError, RecursionError):
        return hold('RESULT_SOURCE_UNVERIFIED')
    payment = data.get('haraiGakuSubData')
    if (data.get('resultCd') != 0 or data.get('haraiGakuDispFlg') is not True
            or type(payment) is not dict or payment.get('APartReturnDispFlg') is not False):
        return hold('RESULT_SOURCE_UNVERIFIED')

    candidates = sorted(key for key in payment if FIELD_NAME.fullmatch(key))
    if not candidates:
        return hold('FIELD_MISSING')
    bindings = _labelled_pairs(document)
    pairs = {key: _pair(payment[key], cars) for key in candidates}
    for key, pair in pairs.items():
        fields[key] = dict(present=1, valid_ordered_pair=int(pair is not None),
                           matches_first_second=int(pair == winning), labelled_exacta=int(bindings[key] == 1))
    if len(bindings) != 1 or sum(bindings.values()) != 1 or next(iter(bindings)) not in pairs:
        return hold('MARKET_LABEL')
    key = next(iter(bindings))
    pair = pairs[key]
    if pair is None or payment[key][0].get('kumiDispFlg') is not True:
        return hold('INVALID_PAYOUT')
    value = payment[key][0].get('haraiGaku')
    yen = official._money(value, '') if type(value) is str and len(value) <= 15 else None
    if yen is None:
        return hold('INVALID_PAYOUT')
    if pair != winning:
        return hold('ORDER_MISMATCH')
    unit = final.get('payout_unit_evidence')
    if (final.get('monetary_comparison_eligible') is not True
            or final.get('payout_unit_state') != 'OFFICIAL_GUIDE_VERIFIED_100_YEN'
            or type(unit) is not dict or unit.get('verified_payout_basis_yen') != 100):
        return hold('UNIT_UNVERIFIED')
    return dict(state='VERIFIED_EXACTA_PAYMENT', fields=fields, payouts_100yen={pair: yen})
