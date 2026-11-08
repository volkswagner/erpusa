import frappe

from erpnext.accounts.doctype.subscription.subscription import Subscription
from erpnext.accounts.doctype.subscription.subscription import DateTimeLikeObject

class SubscriptionOverride(Subscription):
    def create_invoice(
            self,
            from_date: DateTimeLikeObject | None = None,
            to_date: DateTimeLikeObject | None = None,
            posting_date: DateTimeLikeObject | None = None,
        ):
        if self.autocharge_with_stripe and frappe.db.get_single_value("Stripe Plus Settings", "automatically_apply_advance_payments"):
            # store original submit_invoice setting
            original_submit_invoice = self.submit_invoice

            # set to False to prevent invoice from original method from submitting
            self.submit_invoice = 0

            # create invoice and set submit_invoice again
            invoice = super().create_invoice()
            invoice.allocate_advances_automatically = 1
            invoice.set_missing_values()
            invoice.save()
            self.submit_invoice = original_submit_invoice
            
            if original_submit_invoice:
                invoice.submit()

            advance_payments = frappe.db.get_all("Sales Invoice Advance", {'parent': invoice.name}, pluck="reference_name")

            if advance_payments:
                payment_entry = advance_payments[0]
                merchant_payment = frappe.db.exists("Merchant Payment", {'associated_payment_entry': payment_entry})

                if merchant_payment:
                    merchant_payment_doc = frappe.get_doc("Merchant Payment", merchant_payment)
                    merchant_payment_doc.associated_sales_invoice = invoice.name
                    merchant_payment_doc.save()

            return invoice
        else:
            super().create_invoice()