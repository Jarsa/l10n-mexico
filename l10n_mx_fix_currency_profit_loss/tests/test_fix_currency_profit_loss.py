# Copyright 2026 Jarsa
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl.html).

from contextlib import contextmanager
from itertools import product

from odoo import Command
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tools import float_round

from odoo.addons.l10n_mx.tests.common import TestMxCommon

INVOICE = "2019-01-10"  # 20.00
UP = "2019-02-10"  # 22.00
DOWN = "2019-03-10"  # 18.00
ODD = "2019-04-10"  # 19.4321
ODD_2 = "2019-05-10"  # 17.8765
RATES = {INVOICE: 20.0, UP: 22.0, DOWN: 18.0, ODD: 19.4321, ODD_2: 17.8765}
SIDES = ("sale", "purchase")
# Credit note from the button of the invoice, which keeps its rate, the same with
# the rate of the day, and credit note matched from the payment widget.
ROUTES = ("reversal", "reversal_rate", "widget")


@tagged("post_install", "-at_install")
class TestFixCurrencyProfitLoss(TestMxCommon):
    """Whatever the way an invoice and its credit notes are matched, the pending
    tax ends at zero, the paid tax is the one really paid and the exchange
    difference uses a single account."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.company_data["company"]
        cls.mxn = cls.company.currency_id
        # Each rate is valid from the first day of its month
        cls.usd, cls.eur = (
            cls.setup_other_currency(
                code,
                rates=[(f"{d[:8]}01", 1 / rate / ratio) for d, rate in RATES.items()],
            )
            for code, ratio in (("USD", 1), ("EUR", 1.25))
        )
        cls.installments = cls.env["account.payment.term"].create(
            {
                "name": "30% now and 70% later",
                "line_ids": [
                    Command.create({"value_amount": share, "nb_days": days})
                    for share, days in ((30, 0), (70, 30))
                ],
            }
        )
        ref = cls.env["account.chart.template"].ref
        cls.sides = {
            "sale": {
                "sign": 1,
                "types": ("out_invoice", "out_refund"),
                "tax": ref("tax12"),
                "tax_2": ref("ieps_8_sale"),
                "zero": ref("tax9"),
                "partner": cls.company_data["default_account_receivable"],
            },
            "purchase": {
                "sign": -1,
                "types": ("in_invoice", "in_refund"),
                "tax": ref("tax14"),
                "tax_2": ref("ieps_8_purchase"),
                "zero": ref("tax13"),
                "withholding": ref("tax1"),
                "partner": cls.company_data["default_account_payable"],
            },
        }
        cls.partner_mx.bank_ids.allow_out_payment = True
        modules = cls.env.registry._init_modules
        cls.deletes_entries = "l10n_mx_avoid_reversal_entry" in modules

    def setUp(self):
        super().setUp()
        self._restart()

    def _restart(self):
        """Only the entries created from now on count for the balances."""
        last_move = self.env["account.move"].search([], order="id desc", limit=1)
        self.last_move_id = last_move.id or 0

    # ------------------------------------------------------------------
    # Steps
    # ------------------------------------------------------------------

    def _document(self, side, refund=False, date=INVOICE, lines=None, **kwargs):
        lines = lines or [(1000.0, self.sides[side]["tax"])]
        document = self._create_invoice(
            move_type=self.sides[side]["types"][refund],
            partner_id=self.partner_mx,
            date=date,
            invoice_line_ids=[
                self._prepare_invoice_line(name="Line", price_unit=price, tax_ids=taxes)
                for price, taxes in lines
            ],
            **{"currency_id": self.usd, "post": True, **kwargs},
        )
        # An autovacuum does not see the uncommitted entries of the tests and leaves
        # these tables as empty for the planner: the core queries take minutes.
        self.env.cr.execute(
            "ANALYZE account_move, account_move_line, account_partial_reconcile,"
            " account_payment"
        )
        return document

    def _reversal(self, invoice, date, share=1.0, post=True, keep_rate=False):
        """Credit note created with the button of the invoice"""
        refund = self._reverse_invoice(invoice, date=date)
        self.assertEqual(refund.reversed_entry_id, invoice)
        if not keep_rate:
            refund.invoice_currency_rate = refund.expected_currency_rate
        if share != 1.0:
            for line in refund.invoice_line_ids:
                line.quantity = share
        if post:
            refund.action_post()
        return refund

    def _partner_lines(self, moves):
        return moves.line_ids.filtered(
            lambda line: line.account_type in ("asset_receivable", "liability_payable")
        )

    def _apply(self, invoice, refund):
        """Match both documents from the payment widget of the invoice"""
        for line in self._partner_lines(refund):
            if not line.reconciled:
                invoice.js_assign_outstanding_line(line.id)

    def _unmatch_widget(self, invoice, refund):
        lines = self._partner_lines(invoice)
        partials = lines.matched_debit_ids | lines.matched_credit_ids
        partial = partials.filtered(
            lambda partial: refund in partial._get_reconciled_moves()
        )
        invoice.js_remove_outstanding_partial(partial[:1].id)

    def _unmatch_lines(self, invoice, _refund):
        self._partner_lines(invoice).remove_move_reconcile()

    def _refund(self, route, invoice, date, share=1.0, lines=None):
        """Credit note for a share of the invoice, matched with it"""
        if route != "widget":
            return self._reversal(invoice, date, share, keep_rate=route == "reversal")
        side = "sale" if invoice.is_sale_document() else "purchase"
        price = 1000.0 * share
        refund = self._document(
            side, True, date, lines or [(price, self.sides[side]["tax"])]
        )
        self._apply(invoice, refund)
        return refund

    def _rate(self, route, date):
        return 20.0 if route == "reversal" else RATES[date]

    def _pay(self, invoice, date, amount=None, **kwargs):
        if amount:
            kwargs["amount"] = amount
        # Required by l10n_mx_cfdi_account when it is installed
        if "payment_form_id" in self.env["account.payment.register"]._fields:
            kwargs["payment_form_id"] = self.env.ref(
                "l10n_mx_catalogs.c_forma_pago_03"
            ).id
        return self._register_payment(
            invoice, payment_date=date, currency_id=invoice.currency_id.id, **kwargs
        )

    # ------------------------------------------------------------------
    # Checks
    # ------------------------------------------------------------------

    def _new_moves(self):
        return self.env["account.move"].search(
            [("id", ">", self.last_move_id), ("company_id", "=", self.company.id)]
        )

    def _balances(self, side):
        lines = self._new_moves().line_ids.filtered(
            lambda line: line.parent_state == "posted"
        )
        vals = self.sides[side]
        taxes = vals["tax"] | vals["tax_2"] | vals.get("withholding", vals["tax"])
        accounts = {
            "partner": vals["partner"],
            "pending": taxes.cash_basis_transition_account_id,
            "tax": taxes.repartition_line_ids.account_id,
            "loss": self.company.expense_currency_exchange_account_id,
            "gain": self.company.income_currency_exchange_account_id,
            "base": self.company.account_cash_basis_base_account_id,
        }
        return {
            name: float_round(
                sum(
                    lines.filtered(
                        lambda line, account=account: line.account_id in account
                    ).mapped("balance")
                ),
                2,
            )
            + 0.0
            for name, account in accounts.items()
        }

    def _tax_balances(self):
        """Balance of each paid tax account in the cash basis entries"""
        lines = self._new_moves().line_ids.filtered(
            lambda line: (
                line.parent_state == "posted"
                and line.move_id.tax_cash_basis_rec_id
                and line.tax_line_id
            )
        )
        return [
            sum(line.balance for line in group)
            for _account, group in lines.grouped("account_id").items()
        ]

    def _check(self, side, exchange=0.0, tax=0.0, sign=None):
        """Everything is matched.

        :param exchange: positive when a customer document loses, in pesos
        :param tax: tax really paid, in pesos
        """
        sign = sign or self.sides[side]["sign"]
        exchange = round(exchange * sign, 2)
        balances = self._balances(side)
        expected = {
            "partner": 0.0,
            "pending": 0.0,
            "tax": round(-tax * sign, 2),
            "loss": max(exchange, 0.0),
            "gain": min(exchange, 0.0),
            "base": 0.0,
        }
        for name, value in expected.items():
            self.assertAlmostEqual(balances[name], value, 2, (name, balances))
        if not tax:
            for balance in self._tax_balances():
                self.assertAlmostEqual(balance, 0.0, delta=0.005)
        self._check_matched()

    def _check_matched(self):
        moves = self._new_moves()
        self.assertNotIn("draft", moves.mapped("state"))
        documents = moves.filtered(lambda move: move.is_invoice(True))
        self.assertFalse(
            (documents._get_pending_tax_lines() | self._partner_lines(documents))
            .filtered(lambda line: not line.reconciled)
            .mapped(lambda line: (line.move_id.name, line.name, line.amount_residual))
        )

    @contextmanager
    def _case(self, *values):
        with self.subTest(values=values):
            self._restart()
            yield

    # ------------------------------------------------------------------
    # Credit notes
    # ------------------------------------------------------------------

    def test_refund_total(self):
        for side, route, date in product(SIDES, ROUTES, (UP, DOWN)):
            with self._case(side, route, date):
                invoice = self._document(side)
                self._refund(route, invoice, date)
                self._check(side, 1000 * (20 - self._rate(route, date)))

    def test_refund_partial_then_payment(self):
        for side, route, date, paid in product(SIDES, ROUTES, (UP, DOWN), (UP, DOWN)):
            with self._case(side, route, date, paid):
                if paid < date:
                    continue
                invoice = self._document(side)
                self._refund(route, invoice, date, 0.5)
                self._pay(invoice, paid)
                rate = self._rate(route, date)
                if route != "reversal" and paid != date:
                    # Gain with one of them, loss with the other
                    balances = self._balances(side)
                    self.assertEqual(abs(balances["loss"]), 1000)
                    self.assertEqual(abs(balances["gain"]), 1000)
                    self.assertEqual(balances["pending"], 0)
                    self.assertEqual(abs(balances["tax"]), 80 * RATES[paid])
                else:
                    self._check(side, 500 * (40 - rate - RATES[paid]), 80 * RATES[paid])

    def test_payment_then_refund(self):
        for side, route in product(SIDES, ROUTES):
            with self._case(side, route):
                invoice = self._document(side)
                self._pay(invoice, UP, 580)
                self._refund(route, invoice, "2019-02-20", 0.5)
                exchange = 500 * (20 - self._rate(route, UP)) - 1000
                self._check(side, exchange, 80 * 22)

    def test_two_partial_refunds(self):
        for side, routes in product(SIDES, (ROUTES[1:], ROUTES[:0:-1])):
            with self._case(side, routes):
                invoice = self._document(side)
                self._refund(routes[0], invoice, UP, 0.3)
                self._refund(routes[1], invoice, "2019-02-20", 0.7)
                self._check(side, -2000)

    def test_refund_older_than_invoice(self):
        for side, invoiced in product(SIDES, (UP, DOWN)):
            with self._case(side, invoiced):
                refund = self._document(side, True)
                invoice = self._document(side, date=invoiced)
                self._apply(invoice, refund)
                self._check(side, 1000 * (RATES[invoiced] - 20))

    def test_refund_in_pesos_older_than_invoice(self):
        for side, date in product(SIDES, (UP, DOWN)):
            with self._case(side, date):
                refund = self._document(
                    side,
                    True,
                    lines=[(20000, self.sides[side]["tax"])],
                    currency_id=self.mxn,
                )
                invoice = self._document(side, date=date)
                self._apply(invoice, refund)
                self._check(side, 1000 * (RATES[date] - 20))

    def test_vendor_bill_other_currency_and_accounting_date(self):
        """Pesos are converted at the date of the bill, not the accounting one"""
        tax = self.sides["purchase"]["tax"]
        for is_refund in (True, False):
            with self._case(is_refund):
                dollars = self._document("purchase", not is_refund)
                pesos = self._document(
                    "purchase",
                    is_refund,
                    UP,
                    [(22000, tax)],
                    currency_id=self.mxn,
                    post=False,
                )
                pesos.date = DOWN
                pesos.action_post()
                self.assertEqual(pesos.invoice_date.isoformat(), UP)
                self._apply(dollars, pesos)
                self._check("purchase", -2000 if is_refund else 2000)

    def test_refund_other_currency(self):
        """The document in pesos is worth what it says"""
        for side, currency, date in product(SIDES, ("mxn", "usd"), (UP, DOWN)):
            with self._case(side, currency, date):
                rate = RATES[date]
                tax = self.sides[side]["tax"]
                if currency == "mxn":
                    invoice = self._document(side)
                    refund = self._document(
                        side, True, date, [(1000 * rate, tax)], currency_id=self.mxn
                    )
                else:
                    invoice = self._document(
                        side, lines=[(20000, tax)], currency_id=self.mxn
                    )
                    refund = self._document(side, True, date)
                self._apply(invoice, refund)
                self._check(side, 1000 * (20 - rate))

    def test_refund_other_currency_odd_amounts(self):
        for side, date, price in product(
            SIDES, (UP, ODD, ODD_2), (333.33, 777.77, 1234.56)
        ):
            with self._case(side, date, price):
                tax = self.sides[side]["tax"]
                invoice = self._document(side, lines=[(price, tax)])
                pesos = invoice.amount_total * RATES[date]
                refund = self._document(
                    side,
                    True,
                    date,
                    [(round(pesos / 1.16, 2), tax)],
                    currency_id=self.mxn,
                )
                self._apply(invoice, refund)
                self.assertEqual(invoice.amount_residual, 0)
                balances = self._balances(side)
                self.assertEqual((balances["pending"], balances["tax"]), (0, 0))
                self.assertIn(0, (balances["loss"], balances["gain"]))

    def test_refund_two_foreign_currencies(self):
        for side in SIDES:
            with self._case(side):
                invoice = self._document(side)
                refund = self._document(
                    side,
                    True,
                    DOWN,
                    [(20000 / 22.5, self.sides[side]["tax"])],
                    currency_id=self.eur,
                )
                self._apply(invoice, refund)
                balances = self._balances(side)
                self.assertEqual(balances["pending"], 0)
                self.assertEqual(balances["tax"], 0)
                self._check_matched()

    def test_refund_company_currency(self):
        for side, route in product(SIDES, ROUTES):
            with self._case(side, route):
                invoice = self._document(side, currency_id=self.mxn)
                if route != "widget":
                    self._reversal(invoice, UP)
                else:
                    self._apply(
                        invoice, self._document(side, True, UP, currency_id=self.mxn)
                    )
                self._check(side)

    def test_refund_two_invoices(self):
        for side, currency in product(SIDES, ("usd", "mxn")):
            with self._case(side, currency):
                first = self._document(side, lines=[(400, self.sides[side]["tax"])])
                second = self._document(side, lines=[(600, self.sides[side]["tax"])])
                price = 1000 * (22 if currency == "mxn" else 1)
                refund = self._document(
                    side,
                    True,
                    UP,
                    [(price, self.sides[side]["tax"])],
                    currency_id=getattr(self, currency),
                )
                self._apply(first, refund)
                balances = self._balances(side)
                self.assertEqual(balances["tax"], 0)
                self._apply(second, refund)
                self._check(side, -2000)

    def test_one_plan_several_counterparts(self):
        """Invoice, reversal, credit note and payment matched at once"""
        for side in SIDES:
            with self._case(side):
                invoice = self._document(side)
                reversal = self._reversal(invoice, UP, 0.25)
                refund = self._document(
                    side, True, UP, [(250, self.sides[side]["tax"])]
                )
                payment = self._pay(invoice, UP, 580)
                moves = invoice | reversal | refund | payment.move_id
                self._unmatch_lines(invoice, None)
                self._partner_lines(moves).reconcile()
                self._check(side, -2000, 80 * 22)

    def test_one_plan_several_currencies(self):
        """Invoice, credit note and payment matched at once"""
        for side, currencies in product(SIDES, ("usd usd", "usd mxn", "mxn usd")):
            with self._case(side, currencies):
                tax = self.sides[side]["tax"]
                currency, other = (getattr(self, name) for name in currencies.split())
                rate = 20 if currency == self.mxn else 1
                invoice = self._document(
                    side, lines=[(1000 * rate, tax)], currency_id=currency
                )
                price = 11000 if other == self.mxn else 500
                refund = self._document(
                    side, True, UP, [(price, tax)], currency_id=other
                )
                payment = self._pay(invoice, DOWN, 580 * rate)
                self._unmatch_lines(invoice, None)
                self._partner_lines(invoice | refund | payment.move_id).reconcile()
                local = currency == self.mxn
                balances = self._balances(side)
                self.assertEqual((balances["partner"], balances["pending"]), (0, 0))
                sign = self.sides[side]["sign"]
                self.assertEqual(balances["tax"], -sign * (1600 if local else 1440))
                # What one match gains, the other one loses
                self.assertEqual(
                    balances["loss"] + balances["gain"], -sign * 1000 if local else 0
                )
                self._check_matched()

    def test_one_plan_different_taxes(self):
        """Each tax is offset by the ones of several documents"""
        for side, paid in product(SIDES, (0, 1000)):
            with self._case(side, paid):
                tax = self.sides[side]["tax"]
                other = self.sides[side]["tax_2"]
                moves = (
                    self._document(side, lines=[(1000 + paid, tax)])
                    | self._document(side, date=UP, lines=[(500, tax), (100, other)])
                    | self._document(side, True, ODD, [(700, tax)])
                    | self._document(side, True, DOWN, [(800, tax), (100, other)])
                )
                if paid:
                    self._pay(moves[0], INVOICE, paid * 1.16)
                self._partner_lines(moves).filtered(
                    lambda line: not line.reconciled
                ).reconcile()
                balances = self._balances(side)
                self.assertEqual(balances["partner"], 0)
                self.assertEqual(balances["pending"], 0)
                self._check_matched()
                paid_tax = -self.sides[side]["sign"] * paid * 0.16 * 20
                self.assertEqual(
                    sorted(abs(round(balance, 2)) for balance in self._tax_balances()),
                    [0, abs(paid_tax)],
                )

    def test_partial_refunds_other_currency(self):
        """The cents of each match are absorbed. With several taxes the total is
        exact, and only cents move from one tax account to the other."""
        for side, local, several in product(SIDES, (False, True), (False, True)):
            with self._case(side, local, several):
                vals = self.sides[side]
                prices = [(1234.56, vals["tax"])]
                if several:
                    prices.append((321.09, vals["tax"] | vals["tax_2"]))
                currencies = (self.mxn, self.usd) if local else (self.usd, self.mxn)
                rate = 20 if local else 1
                invoice = self._document(
                    side,
                    lines=[(price * rate, taxes) for price, taxes in prices],
                    currency_id=currencies[0],
                )
                for date, share in ((UP, 0.333), (ODD, 0.333), (ODD_2, 0)):
                    share = share or invoice.amount_residual / invoice.amount_total
                    rate = RATES[date] if not local else 1
                    refund = self._document(
                        side,
                        True,
                        date,
                        [(price * share * rate, taxes) for price, taxes in prices],
                        currency_id=currencies[1],
                    )
                    self._apply(invoice, refund)
                balances = self._balances(side)
                self.assertEqual(balances["tax"], 0)
                for balance in self._tax_balances():
                    self.assertAlmostEqual(balance, 0, delta=0.3 if several else 0.005)

    def test_partial_refunds_other_currency_different_taxes(self):
        """However many credit notes there are, the difference between their
        taxes and the ones of the invoice is not taken as rounding"""
        for side in SIDES:
            with self._case(side):
                tax = self.sides[side]["tax"]
                taxes = tax | self.sides[side]["tax_2"]
                invoice = self._document(side, lines=[(1000, tax), (300, taxes)])
                paid = 0
                for index in range(13):
                    prices, low, high = (13.37, 3.33), 0.7, 1.0
                    if index == 12:
                        # Settles the invoice with 0.10 USD more of tax
                        share = invoice.amount_residual / invoice.amount_total
                        prices = (1000 * share - 1.35, 300 * share + 1.25)
                        low, high = 1.2, 3.2
                    lines = [
                        (price * RATES[UP], line_taxes)
                        for price, line_taxes in zip(prices, (tax, taxes), strict=True)
                    ]
                    refund = self._document(side, True, UP, lines, currency_id=self.mxn)
                    self._apply(invoice, refund)
                    previous, paid = paid, self._balances(side)["tax"]
                    self.assertGreater(abs(paid - previous), low)
                    self.assertLess(abs(paid - previous), high)

    def test_refund_other_currency_different_taxes(self):
        """Amounts that are not rounding are kept. A credit note of one cent has
        tax in pesos but not in its currency, so the core cannot move it."""
        for side, (price, name) in product(SIDES, ((0.01, "tax"), (500, "tax_2"))):
            with self._case(side, price):
                vals = self.sides[side]
                invoice = self._document(
                    side, lines=[(20000, vals["tax"])], currency_id=self.mxn
                )
                refund = self._document(side, True, UP, [(price, vals[name])])
                self._apply(invoice, refund)
                self.assertEqual(refund.amount_residual, 0)
                balances = self._balances(side)
                lines = (invoice | refund)._get_pending_tax_lines()
                pending = sum(lines.mapped("amount_residual"))
                self.assertTrue(pending)
                self.assertAlmostEqual(balances["pending"], pending, 2)
                self.assertEqual(balances["base"], 0)

    def test_pending_tax_matched_by_hand(self):
        """The tax already matched is not moved again, but the paid one is"""
        for side in SIDES:
            with self._case(side):
                invoice = self._document(side)
                refund = self._document(
                    side, True, UP, [(500, self.sides[side]["tax"])]
                )
                (invoice | refund)._get_pending_tax_lines().reconcile()
                payment = self._pay(invoice, UP, 580)
                self._unmatch_widget(invoice, payment.move_id)
                moves = invoice | refund | payment.move_id
                self._partner_lines(moves).reconcile()
                self._check(side, -2000, 80 * 22)

    def test_some_pending_tax_matched_by_hand(self):
        for side, with_payment in product(SIDES, (True, False)):
            with self._case(side, with_payment):
                vals = self.sides[side]
                taxes = vals["tax"] | vals["tax_2"]
                invoice = self._document(side, lines=[(1000, taxes)])
                refund = self._document(side, True, UP, [(500, taxes)])
                moves = invoice | refund
                moves._get_pending_tax_lines().filtered(
                    lambda line, tax=vals["tax_2"]: line.tax_line_id == tax
                ).reconcile()
                if with_payment:
                    half = invoice.amount_total / 2
                    payment = self._pay(invoice, UP, half)
                    self._unmatch_widget(invoice, payment.move_id)
                    moves |= payment.move_id
                    self._partner_lines(moves).reconcile()
                else:
                    self._apply(invoice, refund)
                    self._pay(invoice, UP)
                self._check(side, -2000, (40 + 86.4) * 22)

    def test_installments(self):
        for side, route, price in product(SIDES, ROUTES[1:], (1000.0, 333.33)):
            with self._case(side, route, price):
                tax = self.sides[side]["tax"]
                term = {"invoice_payment_term_id": self.installments}
                invoice = self._document(side, lines=[(price, tax)], **term)
                self.assertEqual(len(self._partner_lines(invoice)), 2)
                if route == "widget":
                    refund = self._document(side, True, UP, [(price, tax)], **term)
                    self._apply(invoice, refund)
                else:
                    refund = self._reversal(invoice, UP)
                self._check(side, -2 * price)
                self._partner_lines(invoice)[0].remove_move_reconcile()
                self.assertTrue(invoice.amount_residual)
                self._apply(invoice, refund)
                self._check(side, -2 * price)

    def test_withholding(self):
        taxes = self.sides["purchase"]["tax"] | self.sides["purchase"]["withholding"]
        for route, date in product(ROUTES, (UP, DOWN)):
            with self._case(route, date):
                invoice = self._document("purchase", lines=[(1000, taxes)])
                self.assertEqual(len(invoice._get_pending_tax_lines()), 2)
                self._refund(route, invoice, date, lines=[(1000, taxes)])
                self._check("purchase", 1000 * (20 - self._rate(route, date)))

    def test_several_taxes_odd_amounts(self):
        for side, route, date in product(SIDES, ROUTES, (UP, ODD, ODD_2)):
            with self._case(side, route, date):
                vals = self.sides[side]
                lines = [
                    (333.33, vals["tax"]),
                    (77.77, vals["tax"] | vals["tax_2"]),
                    (15.55, vals["zero"]),
                    (0.03, vals["tax"]),
                ]
                invoice = self._document(side, lines=lines)
                self._refund(route, invoice, date, lines=lines)
                balances = self._balances(side)
                self._check(side, balances["loss"] + balances["gain"], sign=1)

    def test_two_refunds_odd_amounts(self):
        for side in SIDES:
            with self._case(side):
                tax = self.sides[side]["tax"]
                invoice = self._document(side, lines=[(334, tax)])
                self._refund("widget", invoice, ODD, lines=[(123.45, tax)])
                self._refund("widget", invoice, ODD_2, lines=[(210.55, tax)])
                self._check(
                    side,
                    round(123.45 * (20 - RATES[ODD]), 2)
                    + round(210.55 * (20 - RATES[ODD_2]), 2),
                )

    def test_refund_without_cash_basis_taxes(self):
        for side in SIDES:
            with self._case(side):
                invoice = self._document(side)
                refund = self._document(
                    side, True, UP, [(1000, self.env["account.tax"])]
                )
                self._apply(invoice, refund)
                entries = self._new_moves().filtered("tax_cash_basis_rec_id")
                self.assertEqual(entries.tax_cash_basis_origin_move_id, invoice)

    def test_refund_too_small(self):
        """The match is zero in the currency of the invoice"""
        for side in SIDES:
            with self._case(side):
                tax = self.sides[side]["tax"]
                invoice = self._document(side)
                refund = self._document(
                    side, True, UP, [(0.05, tax)], currency_id=self.mxn
                )
                self._apply(invoice, refund)
                entries = self._new_moves().filtered("tax_cash_basis_rec_id")
                self.assertNotIn(invoice, entries.tax_cash_basis_origin_move_id)
                # Known limit: the cent of the credit note stays as paid tax
                self.assertAlmostEqual(abs(self._balances(side)["tax"]), 0.01, 2)

    def test_missing_journal(self):
        invoice = self._document("sale")
        refund = self._document("sale", True, UP)
        self.company.tax_cash_basis_journal_id = False
        with self.assertRaisesRegex(UserError, "no tax cash basis journal"):
            self._apply(invoice, refund)

    def test_reverse_and_cancel(self):
        for side, date in product(SIDES, (UP, DOWN)):
            with self._case(side, date):
                invoice = self._document(side)
                self._reverse_invoice(invoice, is_modify=True, date=date)
                self.assertEqual(invoice.payment_state, "reversed")
                self._new_moves().filtered(lambda move: move.state == "draft").unlink()
                self._check(side)
                self._restart()
                invoice = self._document(side)
                invoice._reverse_moves(
                    [{"date": date, "invoice_date": date}], cancel=True
                )
                self.assertEqual(invoice.payment_state, "reversed")
                self._check(side, 1000 * (20 - RATES[date]))

    # ------------------------------------------------------------------
    # Reversals that the core does not match on posting
    # ------------------------------------------------------------------

    def test_applied_again_with_audit_trail(self):
        if self.deletes_entries:
            self.skipTest("That module deletes entries that the audit trail protects")
        self.company.restrictive_audit_trail = True
        self.test_applied_again()

    def test_applied_again(self):
        for side, unmatch in product(SIDES, ("_unmatch_widget", "_unmatch_lines")):
            with self._case(side, unmatch):
                for route in ROUTES[1:]:
                    self._restart()
                    invoice = self._document(side)
                    refund = self._refund(route, invoice, UP)
                    for _i in range(2):
                        getattr(self, unmatch)(invoice, refund)
                        balances = self._balances(side)
                        sign = self.sides[side]["sign"]
                        self.assertEqual(
                            balances,
                            {
                                "partner": -2320 * sign,
                                "pending": 320 * sign,
                                "tax": 0,
                                "loss": 0,
                                "gain": 0,
                                "base": 0,
                            },
                            (side, route, unmatch),
                        )
                        self._apply(invoice, refund)
                        self._check(side, -2000)

    def test_reversal_unmatched_then_paid(self):
        """Once released, both documents can be paid on their own"""
        for side, unmatch in product(SIDES, ("_unmatch_widget", "_unmatch_lines")):
            with self._case(side, unmatch):
                invoice = self._document(side)
                refund = self._reversal(invoice, UP)
                getattr(self, unmatch)(invoice, refund)
                self._pay(invoice, DOWN)
                self._pay(refund, DOWN)
                balances = self._balances(side)
                self.assertEqual((balances["pending"], balances["tax"]), (0, 0))

    def test_reversal_other_currency(self):
        for side in SIDES:
            with self._case(side):
                invoice = self._document(side)
                refund = self._reversal(invoice, UP, post=False)
                refund.currency_id = self.mxn
                refund.invoice_line_ids.price_unit = 22000
                refund.action_post()
                self._apply(invoice, refund)
                self._check(side, -2000)

    def test_reversal_of_paid_invoice(self):
        for side in SIDES:
            with self._case(side):
                invoice = self._document(side)
                payment = self._pay(invoice, INVOICE)
                refund = self._reversal(invoice, UP)
                self.assertEqual(refund.payment_state, "not_paid")
                payment.action_draft()
                payment.action_cancel()
                self._apply(invoice, refund)
                balances = self._balances(side)
                self.assertEqual((balances["pending"], balances["tax"]), (0, 0))

    def test_reversal_of_partially_paid_invoice(self):
        """The reversal is applied twice: when posted and when the payment is
        released"""
        for side in SIDES:
            with self._case(side):
                invoice = self._document(side)
                payment = self._pay(invoice, UP, 580)
                refund = self._reversal(invoice, UP)
                self.assertEqual(refund.payment_state, "partial")
                self._unmatch_widget(invoice, payment.move_id)
                self._apply(invoice, refund)
                self.assertEqual(refund.amount_residual, 0)
                balances = self._balances(side)
                self.assertEqual((balances["pending"], balances["tax"]), (0, 0))

    def test_reversal_other_tax(self):
        """The core only matches the taxes in common"""
        for side in SIDES:
            with self._case(side):
                vals = self.sides[side]
                other, another = (
                    vals["tax"].copy({"name": name}) for name in ("Other", "Another")
                )
                invoice = self._document(
                    side, lines=[(1000, vals["tax"]), (500, other)]
                )
                refund = self._reversal(invoice, UP, post=False)
                refund.invoice_line_ids[1].tax_ids = another
                refund.action_post()
                self.assertEqual(invoice.amount_residual, 0)
                self._check(side, -3000)

    # ------------------------------------------------------------------
    # Draft documents
    # ------------------------------------------------------------------

    def test_match_draft_documents_other_currency(self):
        for side, local, draft in product(
            SIDES, (False, True), ("refund", "invoice", "both")
        ):
            with self._case(side, local, draft):
                tax = self.sides[side]["tax"]
                invoice = self._document(
                    side,
                    lines=[(20000 if local else 1000, tax)],
                    currency_id=self.mxn if local else self.usd,
                    post=draft == "refund",
                )
                refund = self._document(
                    side,
                    True,
                    UP,
                    [(1000 if local else 22000, tax)],
                    currency_id=self.usd if local else self.mxn,
                    post=draft == "invoice",
                )
                self._apply(invoice, refund)
                (invoice | refund).filtered(
                    lambda move: move.state == "draft"
                ).action_post()
                balances = self._balances(side)
                self.assertEqual((balances["pending"], balances["tax"]), (0, 0))
                self.assertNotIn("draft", self._new_moves().mapped("state"))

    def test_match_draft_documents(self):
        for side, route, draft in product(SIDES, ROUTES, ("refund", "invoice", "both")):
            with self._case(side, route, draft):
                if route == "reversal" or (
                    route == "reversal_rate" and draft != "refund"
                ):
                    continue
                invoice = self._document(side, post=draft == "refund")
                if route == "reversal_rate":
                    refund = self._reversal(invoice, UP, post=False)
                else:
                    refund = self._document(side, True, UP, post=draft == "invoice")
                self._apply(invoice, refund)
                for move in (invoice, refund):
                    if move.state == "draft":
                        move.action_post()
                self._check(side, -2000)

    def test_reset_to_draft(self):
        for side, route in product(SIDES, ROUTES[1:]):
            with self._case(side, route):
                invoice = self._document(side)
                refund = self._refund(route, invoice, UP)
                for moves in (invoice, refund, invoice | refund):
                    moves.button_draft()
                    moves.action_post()
                    self._check(side, -2000)

    def test_edit_and_post_again(self):
        """Changing the amount releases the match, that has to be redone"""
        for side, route in product(SIDES, ROUTES[1:]):
            with self._case(side, route):
                invoice = self._document(side)
                refund = self._refund(route, invoice, UP)
                refund.button_draft()
                refund.invoice_line_ids.price_unit = 500
                refund.action_post()
                if refund.amount_residual:
                    self._apply(invoice, refund)
                self._pay(invoice, UP)
                self._check(side, -2000, 80 * 22)

    def test_edit_draft_and_match_again(self):
        """Nothing is left whether the match survives the edition or not"""
        cases = product(SIDES, ROUTES[1:], (False, True), ("nothing", "tax", "line"))
        for side, route, edit_refund, change in cases:
            with self._case(side, route, edit_refund, change):
                tax = self.sides[side]["tax"]
                invoice = self._document(side)
                refund = self._refund(route, invoice, UP)
                if self.deletes_entries and change != "nothing":
                    # That module fails to post an edited document still matched
                    self._unmatch_widget(invoice, refund)
                move = refund if edit_refund else invoice
                move.button_draft()
                line = move.invoice_line_ids
                if change == "tax":
                    line.tax_ids = tax.copy({"name": f"{route} {edit_refund}"})
                elif change == "line":
                    new_line = self._prepare_invoice_line(price_unit=1000, tax_ids=tax)
                    move.invoice_line_ids = [new_line, Command.delete(line.id)]
                move.action_post()
                self._apply(invoice, refund)
                self._check(side, -2000)

    def test_lock_date(self):
        """The entries go to the first open day"""
        for side, route in product(SIDES, ("widget", "unmatched", *ROUTES[:2])):
            with self._case(side, route):
                self.company.fiscalyear_lock_date = False
                invoice = self._document(side)
                if route == "widget":
                    refund = self._document(side, True, UP)
                elif route == "unmatched":
                    refund = self._reversal(invoice, UP)
                    self._unmatch_widget(invoice, refund)
                before = self._new_moves()
                self.company.fiscalyear_lock_date = "2019-03-31"
                if route in ROUTES[:2]:
                    refund = self._refund(route, invoice, UP)
                else:
                    self._apply(invoice, refund)
                entries = self._new_moves() - before - refund
                dates = set(map(str, entries.mapped("date")))
                # The exchange differences go to the end of the month
                self.assertLessEqual(dates, {"2019-04-01", "2019-04-30"})
                self._check(side, 1000 * (20 - 1 / refund.invoice_currency_rate))

    # ------------------------------------------------------------------
    # Payments
    # ------------------------------------------------------------------

    def test_payment(self):
        for side, date in product(SIDES, (UP, DOWN)):
            with self._case(side, date):
                invoice = self._document(side)
                self._pay(invoice, date, 290)
                self._pay(invoice, date)
                self._check(side, 1000 * (20 - RATES[date]), 160 * RATES[date])

    def test_other_reconciliations(self):
        """Only the matches with pending taxes get the cash basis values"""
        account = self.env["account.account"].create(
            {
                "name": "Bridge",
                "code": "999.99.99",
                "account_type": "asset_current",
                "reconcile": True,
            }
        )
        entry = self.env["account.move"].create(
            {
                "line_ids": [
                    Command.create({"account_id": account.id, "balance": balance})
                    for balance in (100, -100)
                ]
            }
        )
        entry.action_post()
        entry.line_ids.reconcile()
        partial = entry.line_ids.matched_debit_ids
        self.assertTrue(partial)
        self.assertFalse(partial.draft_caba_move_vals)

    def test_edit_paid_document(self):
        """The exchange difference of the pending tax is reversed only once"""
        for side in SIDES:
            with self._case(side):
                invoice = self._document(side)
                payment = self._pay(invoice, UP)
                if self.deletes_entries:
                    self._unmatch_widget(invoice, payment.move_id)
                invoice.button_draft()
                line = self._prepare_invoice_line(
                    price_unit=1000, tax_ids=self.sides[side]["tax"]
                )
                invoice.invoice_line_ids = [
                    line,
                    Command.delete(invoice.invoice_line_ids.id),
                ]
                invoice.action_post()
                self._apply(invoice, payment.move_id)
                self._check(side, -2000, 160 * 22)

    def test_draft_invoice_payment(self):
        """The exchange difference of the pending tax is posted too"""
        for side in SIDES:
            with self._case(side):
                invoice = self._document(side)
                payment = self._pay(invoice, UP)
                self._unmatch_widget(invoice, payment.move_id)
                invoice.button_draft()
                self._apply(invoice, payment.move_id)
                invoice.action_post()
                self._check(side, -2000, 160 * 22)
