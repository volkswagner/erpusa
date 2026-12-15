import frappe
from frappe import _

from erpnext.accounts.doctype.payment_request.payment_request import PaymentRequest

class PaymentRequestOverride(PaymentRequest):
    def get_payment_url(self):
        gateway_settings_doctype = frappe.db.get_value("Payment Gateway", self.payment_gateway, "gateway_settings")
        
        if frappe.get_doc("DocType", gateway_settings_doctype).custom:
            return None
        
        return super().get_payment_url()

    @frappe.whitelist()
    def resend_payment_email(self):
        if self.payment_url and self.status != "Paid":
            self.send_email()
            self.make_communication_entry()
            frappe.msgprint(_("Payment Link resent successfully."))
        else:
            frappe.throw(_("Payment Link couldn't be sent."))