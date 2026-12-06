# Copyright (c) 2025, VolksWagner and contributors
# For license information, please see license.txt

import frappe
import json
from frappe import _
from frappe.model.document import Document
from erpusa.stripe_plus.doctype.stripe_plus_settings.stripe_plus_settings import get_api_key_secret


class MerchantPayment(Document):
	def validate(self):
		self.created_before = self.created
		
		if self.stripe_status == "Available":
			self.is_available_for_payout = 1

	@frappe.whitelist()
	def retry_payment_entry(self):
		associated_subscription = self.associated_subscription or frappe.db.get_value("Sales Invoice", self.associated_sales_invoice, "subscription")

		if associated_subscription:
			frappe.db.set_value(self.doctype, self.name, "associated_subscription", associated_subscription)
			frappe.db.commit()
			frappe.throw(
				title=_("Subscription Found"),
				msg=_("This function is not designed for subscription payments. It is recommended you use the {hyperlink} feature found in the subscription doc. Retry PE anyway?")
				.format(hyperlink=(_('<a href="{url}">{text}</a>')).format(url=frappe.utils.get_url_to_form("Subscription", associated_subscription), text=_("Look for Unallocated Payments"))),
				primary_action={
					'label': _("Retry PE"),
					'server_action': "erpusa.stripe_plus.doctype.merchant_payment.merchant_payment.retry_payment_entry_now",
					'args': {
						'merchant_payment': self.name
					}
				}
			)

		retry_payment_entry_now(self.name)

	@frappe.whitelist()
	def update_transaction_details(self):
		import datetime
		import json
		from erpusa.stripe_plus.api.webhook_receiver import get_charge_details, get_balance_transaction_details

		balance_transaction = frappe.db.get_value("Stripe Transaction", self.source, "balance_transaction")
		metadata = json.loads(frappe.db.get_value("Stripe Transaction", self.source, "transaction_metadata"))
		payment_request = frappe.db.exists("Payment Request", {'reference_name': metadata.get('docname')})
		api_key = get_api_key_secret(payment_gateway=frappe.db.get_value("Payment Request", payment_request, "payment_gateway"))

		if not balance_transaction:
			charge = get_charge_details(self.source, api_key)
			balance_transaction = charge.get('balance_transaction')

		details = get_balance_transaction_details(balance_transaction, api_key)

		self.merchant_transaction_id = details.get('id')
		self.merchant_fee = details.get('fee') / 100
		self.gross_amount = details.get('amount') / 100
		self.net_amount = details.get('net') / 100
		self.created = datetime.datetime.fromtimestamp(details.get('created'))
		self.available_on = datetime.datetime.fromtimestamp(details.get('available_on'))
		self.payment_status = frappe.db.get_value("Stripe Transaction", self.source, "status")
		self.stripe_status = "Failed" if self.payment_status == "failed" else details.get("status").title()
		self.is_available_for_payout = not self.stripe_status == "Failed"
		self.failure_reason = frappe.db.get_value("Stripe Transaction", self.source, "failure_message")

		self.associated_payment_request = payment_request        
		self.customer = frappe.db.get_value(metadata.get("doctype"), metadata.get("docname"), "customer")
		if metadata.get("doctype") == "Sales Order":
			self.associated_sales_order = metadata.get("docname")

		if metadata.get("doctype") == "Sales Invoice":
			self.associated_sales_invoice = metadata.get("docname")

		try:
			self.save()
		except Exception as e:
			frappe.throw(frappe.get_traceback())

		frappe.msgprint(_("Transaction details updated succesfully."))
		return 200

@frappe.whitelist()
def retry_payment_entry_now(merchant_payment=None):
	from erpusa.stripe_plus.api.webhook_receiver import create_payment_entry

	if not merchant_payment:
		data = json.loads(frappe.form_dict.get('args', {}))
		if not data:
			frappe.throw(_("A server error occured. Please try again."))
		merchant_payment = data.get('merchant_payment')

	merchant_payment = frappe.get_doc("Merchant Payment", merchant_payment)
	payment_intent = frappe.get_value("Stripe Transaction", merchant_payment.source, "payment_intent")
	payment_entry = frappe.db.exists("Payment Entry", {'reference_no': payment_intent, 'docstatus': ["!=", 2]})

	if payment_entry:
		merchant_payment.associated_payment_entry = payment_entry
		merchant_payment.save()
		
		frappe.msgprint(
			_("A Payment Entry already exists for this transaction: {payment_entry} and was automatically linked ")
			.format(payment_entry=f'<a href="{frappe.utils.get_url_to_form("Payment Entry", payment_entry)}">{payment_entry}</a>')
		)

	else:
		if not merchant_payment.associated_subscription or frappe.db.get_value("Subscription", merchant_payment.associated_subscription, "autocharge_method") == "Setup Intent":
			payment_entry = create_payment_entry(merchant_payment, True)

		else:
			from erpusa.stripe_plus.api.webhook_receiver_subscription import get_invoice_details, create_payment_entry_from_stripe_invoice

			invoice = frappe.get_value("Stripe Transaction", merchant_payment.source, "invoice")
			api_key = get_api_key_secret(payment_gateway=frappe.db.get_value("Subscription", merchant_payment.associated_subscription, "payment_gateway"))
			invoice_details = get_invoice_details(invoice, api_key)

			payment_entry = create_payment_entry_from_stripe_invoice(invoice_details, merchant_payment.associated_subscription, reference_date=None, return_invoice_id=False, return_payment_id=True, sales_invoice=merchant_payment.associated_sales_invoice)

		if payment_entry:
			frappe.msgprint(
				title=_("Payment Entry Creation Successful"),
				msg=_("Payment Entry created and linked: {payment_entry}").format(payment_entry=f'<a href="${frappe.utils.get_url_to_form("Payment Entry", payment_entry)}">{payment_entry}</a>'),
			)

	return 200