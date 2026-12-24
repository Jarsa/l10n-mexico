# Copyright 2025 Jarsa
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl.html).

from odoo import models
from odoo.exceptions import UserError


class AccountPartialReconcile(models.Model):
    _inherit = "account.partial.reconcile"

    def _get_reconciled_moves(self):
        return (self.debit_move_id | self.credit_move_id).move_id

    def unlink(self):
        """Releasing a match removes its cash basis entries, and with them their
        own matches. Do not release both at once: the core would reverse the
        exchange difference of the latter twice."""
        nested = self.filtered(
            lambda partial: partial._get_reconciled_moves().tax_cash_basis_rec_id & self
        )
        res = super(AccountPartialReconcile, self - nested).unlink()
        if nested:
            nested.exists().unlink()
        return res

    def _collect_tax_cash_basis_values(self):
        """The core skips the matches between an invoice and a credit note, so
        their pending tax stays open. Create a cash basis entry for each
        document, both with the date and the rate of the most recent one: the
        tax they move is the same and offsets itself. All the documents matched
        at once share them, as their taxes may only offset together."""
        if self.env.context.get("refund_exchange_entry"):
            return {}
        refunds = self.filtered(
            lambda partial: partial._get_reconciled_moves()._is_invoice_and_refund()
        )
        res = super()._collect_tax_cash_basis_values()
        refund_lines = refunds.debit_move_id | refunds.credit_move_id
        for partial in refunds:
            for line in partial.debit_move_id | partial.credit_move_id:
                partial._add_refund_cash_basis_values(res, line, refund_lines)
        order = {partial: index for index, partial in enumerate(self)}
        for move_values in res.values():
            move_values["partials"].sort(key=lambda values: order[values["partial"]])
            move = move_values["move"]
            counterparts = self.env["account.move"].union(
                *(values["counterpart_move"] for values in move_values["partials"])
            )
            # The lines are shared by all the partials of the document. With other
            # counterparts, the core already limits them to what is still open.
            if (move | counterparts)._is_invoice_and_refund():
                settled = (move | counterparts)._get_settled_pending_taxes()
                move_values["to_process_lines"] = [
                    (treatment, line)
                    for treatment, line in move_values["to_process_lines"]
                    if treatment != "tax" or line.tax_line_id not in settled
                ]
        self._round_refund_cash_basis_rates(res)
        return res

    def _add_refund_cash_basis_values(self, all_values, line, refund_lines):
        """Add to the values of the core the ones of a document matched with its
        credit note, or the other way around."""
        self.ensure_one()
        move = line.move_id
        moves = self._get_reconciled_moves()
        settled = moves._get_settled_pending_taxes()
        if settled and moves._get_pending_tax_lines().tax_line_id == settled:
            return
        move_values = all_values.get(move.id) or move._collect_tax_cash_basis_values()
        if not move_values:
            return
        if not self.company_id.tax_cash_basis_journal_id:
            raise UserError(
                self.env._(
                    "There is no tax cash basis journal defined for the '%s' company.",
                    self.company_id.display_name,
                )
            )
        amount, total = self.amount, move_values["total_balance"]
        if move_values["currency"] != move.company_currency_id:
            amount = (
                self.debit_amount_currency
                if line == self.debit_move_id
                else self.credit_amount_currency
            )
            total = move_values["total_amount_currency"]
        # Ignore the exchange difference
        if move_values["currency"].is_zero(amount):
            return
        all_values[move.id] = move_values
        move_values.setdefault("partials", []).append(
            {
                "partial": self,
                "percentage": amount / total,
                "both_move_posted": set(moves.mapped("state")) == {"posted"},
                "counterpart_move": moves - move,
                **self._get_refund_cash_basis_values(move_values, refund_lines),
            }
        )

    def _get_refund_cash_basis_values(self, move_values, refund_lines):
        self.ensure_one()
        lines = self.debit_move_id | self.credit_move_id
        own = lines.filtered(lambda line: line.move_id == move_values["move"])
        candidates = lines
        if len(lines.currency_id) == 1:
            candidates = refund_lines.filtered(
                lambda line: line.currency_id == lines.currency_id
            )
        newest = max(candidates, key=lambda line: (line.date, line.id))
        # Amounts in company currency are fixed: the other document adapts
        local = lines.filtered(
            lambda line: line.currency_id == line.company_currency_id
        )
        foreign = lines - local if local else own
        amount = (
            self.debit_amount_currency
            if foreign == self.debit_move_id
            else self.credit_amount_currency
        )
        res = {
            "payment_date": newest.date,
            "is_converted": len(lines.currency_id) > 1 and own != (local or newest),
        }
        if len(lines.currency_id) == 1:
            res["payment_rate"] = (
                newest.balance and newest.amount_currency / newest.balance
            )
        elif local:
            # Rate used by the core to match both documents
            rate = self.env["res.currency"]._get_conversion_rate(
                local.company_currency_id,
                foreign.currency_id,
                local.company_id,
                local.move_id.invoice_date or local.date,
            )
            res["payment_rate"] = rate if own == foreign else 1.0
            if own == local:
                # The partial does not include the exchange difference
                res["percentage"] = min(amount / rate / move_values["total_balance"], 1)
        else:
            res["payment_rate"] = self.amount and amount / self.amount
        return res

    def _get_cash_basis_tax_amounts(self, move_values):
        """Tax of each partial of a document: its exact share, what the core is
        going to move, and the rounding accepted in each of them."""
        lines = [
            line
            for treatment, line in move_values["to_process_lines"]
            if treatment == "tax"
        ]
        rounding = move_values["currency"].rounding
        # Half a cent for each tax and another one for the amount of the partial
        share_rounding = (len(lines) + 1) * rounding / 2
        # Each entry already matched with a line may have left a cent in it
        residual_rounding = rounding * sum(
            len(line.matched_debit_ids | line.matched_credit_ids) + 1 for line in lines
        )
        total = sum(abs(line.amount_currency) for line in lines)
        residual = sum(abs(line.amount_residual_currency) for line in lines)
        amounts = {}
        for values in move_values["partials"]:
            amount = sum(
                line.currency_id.round(abs(line.amount_currency) * values["percentage"])
                for line in lines
            )
            if values is move_values["partials"][-1] and move_values["is_fully_paid"]:
                amount = residual
            residual -= amount
            amounts[values["partial"]] = (
                values,
                (total * values["percentage"], share_rounding),
                (amount, residual_rounding),
            )
        return amounts

    def _round_refund_cash_basis_rates(self, all_values):
        """Documents in different currencies round their taxes separately. Absorb
        those cents in the rate so that nothing is left in the paid tax. The
        exact shares tell them apart from documents with different taxes."""
        amounts = {
            key: self._get_cash_basis_tax_amounts(move_values)
            for key, move_values in all_values.items()
        }
        for key in all_values:
            for partial, (values, *own) in amounts[key].items():
                other = amounts.get(values["counterpart_move"].id, {}).get(partial)
                if not values.get("is_converted") or not other:
                    continue
                other_values, *other = other
                rate, other_rate = values["payment_rate"], other_values["payment_rate"]
                amount, other_amount = own[1][0], other[1][0]
                if not (amount and other_amount and rate and other_rate):
                    continue
                if all(
                    abs(tax / rate - other_tax / other_rate)
                    <= rounding / rate + other_rounding / other_rate
                    for (tax, rounding), (other_tax, other_rounding) in zip(
                        own, other, strict=True
                    )
                ):
                    values["payment_rate"] = amount / other_amount * other_rate
