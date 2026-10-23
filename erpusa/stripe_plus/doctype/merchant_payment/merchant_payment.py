# Copyright (c) 2025, VolksWagner and contributors
# For license information, please see license.txt

import frappe
import json
from frappe import _
from frappe.model.document import Document


class MerchantPayment(Document):
	def validate(self):
		self.created_before = self.created
		
		if self.stripe_status == "Available":
			self.is_available_for_payout = 1

	@frappe.whitelist()
	def retry_payment_entry(self):
		if self.associated_subscription or (self.associated_sales_invoice and frappe.db.get_value("Sales Invoice", self.associated_sales_invoice, "subscription")):
			frappe.throw(
				title=_("Subscription Found"),
				msg=_("This function is not designed for subscription payments. It is recommended you use the 'Look for Unallocated Payments' feature found in the subscription doc as this action is not reversible. Retry PE anyway?"),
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
def retry_payment_entry_now(merchant_payment=None):
	from erpusa.stripe_plus.api.webhook_receiver import create_payment_entry

	if not merchant_payment:
		data = json.loads(frappe.form_dict.get('args', {}))
		if not data:
			frappe.throw(_("A server error occured. Please try again."))
		merchant_payment = data.get('merchant_payment')
		
	mp_doc = frappe.get_doc("Merchant Payment", merchant_payment)
	payment_entry = create_payment_entry(mp_doc, True)

	if payment_entry:
		frappe.msgprint(
			title=_("Payment Entry Creation Successful"),
			msg=_("Payment Entry created and linked: {payment_entry}").format(payment_entry=f'<a href="${frappe.utils.get_url_to_form("Payment Entry", payment_entry)}">{payment_entry}</a>'),
			alert=True
		)
