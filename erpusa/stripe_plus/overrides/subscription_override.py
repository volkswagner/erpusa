import frappe

from erpnext.accounts.doctype.subscription.subscription import Subscription
from erpnext.accounts.doctype.subscription.subscription import DateTimeLikeObject
from erpusa.stripe_plus.doctype.stripe_plus_settings.stripe_plus_settings import get_api_key_secret
from decimal import Decimal, ROUND_DOWN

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

            # update Merchant Payment and set invoice
            if advance_payments:
                payment_entry = advance_payments[0]
                merchant_payment = frappe.db.exists("Merchant Payment", {'associated_payment_entry': payment_entry})

                if merchant_payment:
                    merchant_payment_doc = frappe.get_doc("Merchant Payment", merchant_payment)
                    merchant_payment_doc.associated_sales_invoice = invoice.name
                    merchant_payment_doc.save()

            # create a payment directly to the invoice if Setup Intent method
            if invoice and self.autocharge_method == "Setup Intent" and self.stripe_subscription_id:
                import stripe
                stripe.api_key = get_api_key_secret(payment_gateway=self.payment_gateway)
                setup_intent = stripe.SetupIntent.retrieve(self.stripe_subscription_id)
                payment_method_id = setup_intent.payment_method
                customer_id = setup_intent.customer
                amount_in_decimal = (Decimal(str(invoice.grand_total)) * 100).quantize(Decimal("1"), rounding=ROUND_DOWN)
                amount_in_int = int(amount_in_decimal)

                stripe.PaymentIntent.create(
                    amount=amount_in_int,
                    currency="usd",
                    customer=customer_id,
                    payment_method=payment_method_id,
                    off_session=True,
                    confirm=True,
                    metadata={
                        'doctype': "Sales Invoice",
                        'docname': invoice.name
                    }
                )

            return invoice
        else:
            super().create_invoice()