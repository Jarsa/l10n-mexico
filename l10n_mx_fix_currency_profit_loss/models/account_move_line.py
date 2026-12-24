# Copyright 2025 Jarsa
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl.html).

from odoo import api, models


class AccountMoveLine(models.Model):
    _inherit = "account.move.line"

    def _prepare_exchange_difference_move_vals(
        self, amounts_list, company=None, exchange_date=None, **kwargs
    ):
        """The pending tax of an invoice and its reversal is matched directly.
        Its exchange difference offsets the one of the total, so it goes to the
        same account and not to the opposite one. The cash basis entries already
        receive the account from the core."""
        lines = self
        if "exchange_account_per_move" not in self.env.context:
            accounts = {}
            for line, amounts in zip(self, amounts_list, strict=True):
                move = line.move_id
                if line.tax_line_id.tax_exigibility == "on_payment" and move.is_invoice(
                    include_receipts=True
                ):
                    amount = amounts.get("amount_residual") or amounts.get(
                        "amount_residual_currency", 0.0
                    )
                    # The receivable/payable has the opposite sign of the document
                    if line.balance * move.direction_sign > 0:
                        amount = -amount
                    accounts[move] = self._get_exchange_account(
                        line.company_id, amount
                    ).id
            lines = self.with_context(exchange_account_per_move=accounts)
        return super(AccountMoveLine, lines)._prepare_exchange_difference_move_vals(
            amounts_list, company=company, exchange_date=exchange_date, **kwargs
        )

    @api.model
    def _prepare_reconciliation_single_partial(
        self, debit_values, credit_values, shadowed_aml_values=None
    ):
        res = super()._prepare_reconciliation_single_partial(
            debit_values, credit_values, shadowed_aml_values=shadowed_aml_values
        )
        lines = debit_values["aml"] | credit_values["aml"]
        if res.get("exchange_values") and lines.move_id._is_invoice_and_refund():
            res["exchange_values"]["is_invoice_refund"] = True
        return res

    @api.model
    def _create_exchange_difference_moves(self, exchange_diff_values_list):
        """The cash basis entries of an invoice and a credit note already include
        their exchange difference: matching it must not create another one."""
        flags = [
            vals.get("is_invoice_refund", False) for vals in exchange_diff_values_list
        ]
        # All at once as the core, unless both kinds are mixed: their order matters
        batches = [(any(flags), exchange_diff_values_list)]
        if len(set(flags)) > 1:
            batches = [
                (flag, [vals])
                for flag, vals in zip(flags, exchange_diff_values_list, strict=True)
            ]
        moves = self.env["account.move"]
        for flag, batch in batches:
            # no_cash_basis would drop the match when the entry is posted
            lines = self.with_context(refund_exchange_entry=flag)
            moves += super(AccountMoveLine, lines)._create_exchange_difference_moves(
                batch
            )
        return moves.with_env(self.env)

    def _reconcile_plan_with_sync(self, plan_list, all_amls):
        """Matches without these values are dropped when one of their entries is
        posted. The core does not set them on the direct match between the
        pending tax of an invoice and its reversal nor on its exchange
        difference."""
        lines = self
        if "on_payment" in all_amls.tax_line_id.mapped("tax_exigibility"):
            lines = self.with_context(add_caba_vals=True)
        return super(AccountMoveLine, lines)._reconcile_plan_with_sync(
            plan_list, all_amls
        )

    def remove_move_reconcile(self):
        """Unmatching the total of an invoice and its reversal also releases
        their pending tax, as the payment widget does."""
        partials = self.matched_debit_ids | self.matched_credit_ids
        # Collected first: releasing a match may delete the entries of another one
        reversals = [
            moves
            for moves in {partial._get_reconciled_moves() for partial in partials}
            if moves._is_invoice_and_refund() and moves._get_pending_tax_partials()
        ]
        for moves in reversals:
            moves._remove_reconciliation_between_moves()
        return super().remove_move_reconcile()
