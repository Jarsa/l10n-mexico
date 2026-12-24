# Copyright 2026 Jarsa
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl.html).

from odoo import models


class AccountMove(models.Model):
    _inherit = "account.move"

    def _is_invoice_and_refund(self):
        """Two customer or two vendor documents: being matched together, one is
        the credit note of the other."""
        return len(self) == 2 and (
            all(move.is_sale_document(include_receipts=True) for move in self)
            or all(move.is_purchase_document(include_receipts=True) for move in self)
        )

    def _get_pending_tax_lines(self):
        return self.line_ids.filtered(
            lambda line: line.tax_line_id.tax_exigibility == "on_payment"
        )

    def _get_pending_tax_partials(self):
        """Direct matches between the pending taxes of the documents, like the
        ones made by the core when it posts a reversal."""
        lines = self._get_pending_tax_lines()
        return lines.matched_debit_ids & lines.matched_credit_ids

    def _get_settled_pending_taxes(self):
        """Taxes matched directly between both documents until one of them has
        nothing left, so the cash basis entries must not move them again."""
        lines = self._get_pending_tax_lines()
        return self._get_pending_tax_partials().debit_move_id.tax_line_id.filtered(
            lambda tax: any(
                all(
                    line.currency_id.is_zero(line.amount_residual_currency)
                    for line in lines & move.line_ids
                    if line.tax_line_id == tax
                )
                for move in self
            )
        )

    def _post(self, soft=True):
        """Matching a draft document leaves its cash basis and exchange entries
        in draft too. When the document is posted, the core only posts the cash
        basis entry of one of the documents and misses the exchange difference
        of the pending tax."""
        posted = super()._post(soft=soft)
        lines = posted.line_ids
        partials = (lines.matched_debit_ids | lines.matched_credit_ids).filtered(
            lambda partial: (
                set(partial._get_reconciled_moves().mapped("state")) == {"posted"}
            )
        )
        if partials:
            drafts = self.search(
                [
                    ("state", "=", "draft"),
                    "|",
                    ("tax_cash_basis_rec_id", "in", partials.ids),
                    ("id", "in", partials.exchange_move_id.ids),
                ]
            )
            if drafts:
                drafts._post(soft=False)
        return posted
