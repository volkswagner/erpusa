import datetime
import json
import frappe
import stripe
from decimal import Decimal
from frappe import _
from frappe.utils import fmt_money, get_url_to_form, today, now, split_emails
from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice
from frappe.exceptions import TimestampMismatchError
from erpusa.stripe_plus.doctype.stripe_plus_settings.stripe_plus_settings import get_bank_account_for_payment_entry
from erpusa.stripe_plus.api.webhook_receiver_subscription import receive_stripe_subscription_events

# stripe transaction fields
ST_FIELDS = [
    "stripe_transaction_id",
    "created",
    "object",
    "status",
    "description",
    "transaction_metadata",
    "destination",
    "livemode",
    "amount",
    "currency",
    "application",
    "application_fee",
    "application_fee_amount",
    "failure_balance_transaction",
    "failure_code",
    "failure_message",
    "paid",
    "refunded",
    "customer",
    "on_behalf_of",
    "invoice",
    "order",
    "payment_intent",
    "receipt_email",
    "receipt_url",
    "gross_amount",
    "captured",
    "amount_captured",
    "amount_refunded",
    "dispute",
    "disputed",
    "transfer_data",
    "transfer_group",
    "fraud_details",
    "advice_code",
    "network_advice_code",
    "network_decline_code",
    "network_status",
    "outcome_type",
    "risk_level",
    "reason",
    "seller_message",
    "payment_method",
    "payment_method_type",
    "payment_method_details",
    "card_status",
    "card_funding",
    "card_authorization_code",
    "card_network_transaction_id",
    "card_brand",
    "card_maximum_amount_capturable",
    "card_cvc_check",
    "source",
    "source_name",
    "source_funding",
    "source_metadata",
    "source_object",
    "source_customer",
    "source_fingerprint",
    "balance_transaction",
    "fee_details",
    "data_source",
]

# balance transaction fields
BT_FIELDS = [
    "bt_status",
    "bt_type",
    "bt_description",
    "bt_net",
    "bt_amount",
    "bt_fee",
]

# stripe payout fields
PO_FIELDS = [
    "stripe_payout_id",
    "created",
    "status",
    "description",
    "metadata",
    "destination",
    "livemode",
    "currency",
    "application",
    "application_fee",
    "application_fee_amount",
    "failure_balance_transaction",
    "failure_code",
    "failure_message",
    "type",
    "amount",
    "arrival_date",
    "automatic",
    "method",
    "statement_descriptor",
    "trace_id",
    "original_payout",
    "reconciliation_status",
    "reversed_by",
    "balance_transaction",
]

# payment completion estimate (for pending payment email)
METHOD_PROCESSING_DAYS = {
    "us_bank_account": "3-5",
    "sepa_debit": "5-7",
    "bacs_debit": "3"
}

@frappe.whitelist(allow_guest=True)
def receive_stripe_events():
    payload = frappe.request.get_data()
    sig_header = frappe.request.headers.get("Stripe-Signature")
    
    frappe.enqueue(
        "erpusa.stripe_plus.api.webhook_receiver.process_stripe_events",
        queue='short',
        enqueue_after_commit=False,
        payload=payload,
        sig_header=sig_header
    )
    
def process_stripe_events(payload, sig_header):
    validators = frappe.db.get_all("Stripe Plus Settings Webhook Validator", pluck="name")
    
    # verify if signing secret matches an entry in Stripe Plus Settings
    for validator in validators:
        stripe_settings_doc = frappe.get_doc("Stripe Plus Settings Webhook Validator", validator)
        secret = stripe_settings_doc.get_password("signing_secret")
        settings = frappe.get_doc("Stripe Settings", stripe_settings_doc.stripe_settings)
        api_key = settings.get_password("secret_key")

        try:
            event = stripe.Webhook.construct_event(
                payload=payload,
                sig_header=sig_header,
                secret=secret
            )

            data = json.loads(payload)

            # store the id, data and attached object in the event
            id = data.get("id")
            type = data.get("type")
            data = data.get("data")["object"]

            # create or update a Stripe Log using the event details
            sl_doc_name =  frappe.db.exists("Stripe Log", {"event_id": data.get("id")})
            
            if not sl_doc_name:
                log_doc = frappe.new_doc("Stripe Log")
            else:
                log_doc = frappe.get_doc("Stripe Log", sl_doc_name)

            log_doc.datetime_received = now()
            log_doc.name = id
            log_doc.event_id = id
            log_doc.event_type = type
            log_doc.event_data = data

            try:
                log_doc.flags.ignore_permissions = True
                log_doc.save()
                
            except Exception as e:
                frappe.log_error(frappe.get_traceback(), _("Error Saving Stripe Log Document"))

            # create transaction doc
            if data.get("object") in ["charge", "payment_intent", "setup_intent", "refund"] and type in ["payment_intent.succeeded", "charge.pending", "charge.updated", "charge.succeeded", "charge.failed"]:
                create_update_stripe_transaction(data, api_key, type, log_doc)
                
            # create payout doc
            elif data.get("object") == "payout" and type in ["payout.created", "payout.paid"]:
                create_update_stripe_payout(data, log_doc, api_key)
            
            # process subscription-related events  
            elif data.get("object") in ["invoice", "customer", "subscription"]:
                receive_stripe_subscription_events(data, type)

            return "", 200
        
        except stripe.error.SignatureVerificationError:
            continue

def create_update_stripe_transaction(data, api_key, event_type=None, log_doc=None, remark=None, payout=None, return_mp_doc=False):
    # check if transaction is already recorded; return id if yes, otherwise create new doc
    st_doc_name = frappe.db.exists("Stripe Transaction", data.get("id"))

    if st_doc_name:
        doc = frappe.get_doc("Stripe Transaction", data.get("id"))

    else:
        doc = frappe.new_doc("Stripe Transaction")
        doc.stripe_transaction_id = data.get("id")
        
    # set common field values and metadata
    for field in ST_FIELDS:
        if field in data: 
            # if data is special—date or currency—perform additional validation
            if field == "currency":
                doc.set(field, data.get(field).upper())

            elif field == "created":
                doc.set(field, datetime.datetime.fromtimestamp(data.get(field)))

            elif "date" in field:
                doc.set(field, datetime.datetime.fromtimestamp(data.get(field)))

            elif "amount" in field and data.get(field):
                doc.set(field, data.get(field)/100)

            else:
                doc.set(field, data.get(field))
                
    doc.set("transaction_metadata", data.get("metadata"))

    # set values if data has outcome
    if data.get("outcome"):
        for key, value in data["outcome"].items():
            if key == "type":
                doc.set("outcome_type", value)

            else:
                doc.set(key, value)

    # set values if data has payment_method_details
    if data.get("payment_method_details"):
        pm_details = data.get("payment_method_details")

        doc.set("payment_method_type", pm_details.get("type"))

        if pm_details.get("type") == "card":
            for key, value in pm_details.get("card").items():
                doc.set("card_" + key, value)

            doc.set("card_cvc_check", pm_details.get("card")["checks"]["cvc_check"])
    
    # set values if data has source
    if data.get("source"):
        for key, value in data.get("source").items():
            if key == "id":
                doc.set("source", value)

            else:
                doc.set(key, value)

    # set values if data has balance transaction
    if data.get("balance_transaction"):
        balance_transaction = get_balance_transaction_details(data.get("balance_transaction"), api_key)

        for key, value in balance_transaction.items():
            if "bt_" + key in BT_FIELDS:
                if "bt_" + key in ["bt_net", "bt_amount", "bt_fee"]:
                    doc.set("bt_" + key, value/100)
                else:
                    doc.set("bt_" + key, value)

        if balance_transaction["fee_details"]:
            for fee_detail in balance_transaction["fee_details"]:
                if not frappe.db.exists("Stripe Fee Detail", {"parent": data.get('id'), "description": fee_detail["description"]}):
                    fee_detail_temp = fee_detail
                    fee_detail_temp["currency"] = fee_detail_temp["currency"].upper()
                    fee_detail_temp["amount"] = fee_detail_temp["amount"]/100
                    doc.append("fee_details", fee_detail_temp)
    
    # update history
    if log_doc:
        doc.append("data_source", {
            'stripe_log': log_doc.name,
            "status": log_doc.event_type,
            "datetime_received": log_doc.datetime_received
        })
    
    # link payout with transaction and add remarks for the update 
    if payout:
        doc.payout = payout

    if remark and doc.status != data.get("status"):
        doc.append("remarks", {
            "remark": remark
        })
    
    try:
        doc.flags.ignore_permissions = True
        doc.save()

    except TimestampMismatchError:
        pass
        
    except Exception as e:
        frappe.log_error(frappe.get_traceback(), _("Error Saving Stripe Transaction Document"))

    if not doc.object == "charge":
        return

    metadata = doc.transaction_metadata
    handle_email_sending_and_logging(doc, data, metadata)
    mp_doc = handle_accounting_automation(doc, metadata, api_key, event_type)

    if return_mp_doc:
        return mp_doc         

def handle_email_sending_and_logging(doc, data, metadata):
    # get the recipient email and send a payment feedback to user
    doc.reload()

    # check if event_type is valid
    if doc.status not in ["succeeded", "pending"]:
        return

    payment_request_docname = frappe.db.exists("Payment Request", {"reference_name": metadata.get("docname"), "docstatus": ["!=", 2]})

    # check if payment request is valid
    if not (payment_request_docname and frappe.db.get_value("Payment Request", payment_request_docname, "email_to")):
        return

    # check if Stripe Transaction is exists
    if not frappe.db.exists("Stripe Transaction", data.get("id")):
        return

    # check if email has already been created for the transaction
    if frappe.db.exists("Email Queue", {"reference_name": f"{doc.name}_{doc.status}"}) or frappe.db.exists("Email Queue", {"reference_name": doc.name}):
        return

    started_from_pending = frappe.db.count("Stripe Transaction Email Log", filters={"parent": doc.name, "status": "pending"}) and doc.status == "succeeded"
    
    frappe.sendmail(
        recipients=split_emails(frappe.db.get_value("Payment Request", payment_request_docname, "email_to")),
        subject="Your payment was successfully processed" if started_from_pending else "Thank you for your payment",
        message=frappe.render_template(
            "erpusa/templates/html/payment_receipt.html",
            {
                "started_from_pending": started_from_pending,
                "processing_days": METHOD_PROCESSING_DAYS.get(doc.payment_method_type),
                "status": doc.status,
                "receipt_url": data.get("receipt_url"),
            },
        ),
        reference_doctype="Stripe Transaction",
        reference_name=f"{doc.name}_{doc.status}",
        now=True
    )

    # check if email was really sent and update email history
    email_log_name = frappe.db.exists("Email Queue", {"reference_name": f"{doc.name}_{doc.status}"})

    if not email_log_name:
        return

    doc_logged_emails = [email_log.email_reference for email_log in doc.email_log]

    if email_log_name in doc_logged_emails:
        return

    email_log_status = frappe.db.get_value("Email Queue", email_log_name, "status")
    email_log_datetime_date = None

    if email_log_status == "Sent":
        email_log_datetime_date = frappe.db.get_value("Email Queue", email_log_name, "modified")

    doc.append("email_log", {
        "email_reference": email_log_name,
        "status": doc.status,
        "datetime_sent": email_log_datetime_date
    })

    try:
        doc.flags.ignore_permissions = True
        doc.save()

    except TimestampMismatchError:
        pass
        
    except Exception as e:
        frappe.log_error(frappe.get_traceback(), _("Error Logging Email"))

def handle_accounting_automation(doc, metadata, api_key, event_type=None):
    doc.reload()

    # check if processing is from a charge event and check if event type is succeeded 
    if event_type and event_type not in ["charge.succeeded", "charge.updated", "charge.failed"]:
        return

    # check if payment is successful
    if doc.status not in ["pending", "succeeded", "failed"]:
        return

    # create a Merchant Payment doc
    mp_doc = create_update_merchant_payment(doc, metadata, api_key)
    
    # check if merchant payment doc from before was successfully created
    if not (mp_doc and frappe.db.exists("Merchant Payment", mp_doc.name)):
        return

    if doc.status == "failed":
        notify_user_failed_payment(mp_doc)
        return

    if doc.status in ["pending", "succeded"]:
        # verify the metadata to create invoice
        if (metadata and metadata.get('doctype') and metadata.get('docname')) and (doc.paid and doc.receipt_url):
            if metadata.get('doctype') == "Sales Order":
                create_sales_invoice(metadata.get('docname'), mp_doc)

            if doc.balance_transaction:
            # create a Payment Entry doc
                create_payment_entry(mp_doc)

    return mp_doc

def create_update_stripe_payout(data, log_doc, api_key):
    # check if transaction is already recorded; return id if yes, otherwise create new doc
    if frappe.db.exists("Stripe Payout", data.get("id")):
        doc = frappe.get_doc("Stripe Payout", data.get("id"))
    else:
        doc = frappe.new_doc("Stripe Payout")
        doc.stripe_payout_id = data.get("id")
    
    # set common field values
    for field in PO_FIELDS:
        if field in data: 
            # if data is special—date or currency—perform additional validation
            if field == "currency":
                doc.set(field, data.get(field).upper())

            elif field == "created":
                doc.set(field, datetime.datetime.fromtimestamp(data.get(field)))

            elif "date" in field:
                doc.set(field, datetime.datetime.fromtimestamp(data.get(field)))

            elif field == "amount":
                doc.set(field, data.get(field)/100)

            else:
                doc.set(field, data.get(field))

    # set balance transaction values
    if data.get("balance_transaction"):
        balance_transaction = get_balance_transaction_details(data.get("balance_transaction"), api_key)

        for key, value in balance_transaction.items():
            if "bt_" + key in BT_FIELDS:
                if "bt_" + key in ["bt_net", "bt_amount", "bt_fee"]:
                    doc.set("bt_" + key, value/100)
                else:
                    doc.set("bt_" + key, value)

        if balance_transaction["fee_details"]:
            for fee_detail in balance_transaction["fee_details"]:
                if not frappe.db.exists("Stripe Fee Detail", {"parent": data.get('id'), "description": fee_detail["description"]}):
                    fee_detail_temp = fee_detail
                    fee_detail_temp["currency"] = fee_detail_temp["currency"].upper()
                    fee_detail_temp["amount"] = fee_detail_temp["amount"]/100
                    doc.append("fee_details", fee_detail_temp)
    
    # update history
    doc.append("data_source", {
        'stripe_log': log_doc.name,
        "status": log_doc.event_type,
        "datetime_received": log_doc.datetime_received
    })

    try:
        doc.flags.ignore_permissions = True
        doc.save()

    except TimestampMismatchError:
        pass
        
    except Exception as e:
        frappe.log_error(frappe.get_traceback(), _("Error Saving Stripe Payout Document"))
    
    if not doc.status == "paid":
        return

    # validate stripe payout data
    sources, stripe_fees = validate_stripe_payout_data(doc, api_key)
    frappe.log_error(str(sources and stripe_fees is not None))
    if not (sources and stripe_fees is not None):
        return
        
    # create journal entry
    je_doc = create_journal_entry(doc, sources, stripe_fees/100)
    
    if je_doc:
        doc.journal_entry = je_doc.name

    try:
        doc.flags.ignore_permissions = True
        doc.save()

    except TimestampMismatchError:
        pass
        
    except Exception as e:
        frappe.log_error(frappe.get_traceback(), _("Error Saving Stripe Payout Document"))

def validate_stripe_payout_data(doc, api_key):
    doc.reload()

    # check for minimum balance
    from packaging import version
    current_version = version.parse(stripe.VERSION)
    target_version = version.parse("12.1.0b2")

    minimum_balance = 0
    if current_version >= target_version:
        account = stripe.Account.retrieve()

        if account:
            default_currency = account.get('business_profile', {}).get('default_currency') or "usd"
            balance_settings = stripe.BalanceSettings.retrieve(
                stripe_account=account.get('id'),
            )

            if balance_settings:
                minimum_balance = balance_settings.get('payments', {}).get('payouts', {}).get('minimum_balance_by_currency', {}).get(default_currency)

    balance_transactions = stripe.BalanceTransaction.list(payout=doc.name, limit=100)
    sources = []
    charges = 0.0
    stripe_fees = 0.0
    refunds = 0.0
    adjustments = 0.0

    # update charges involved in payout and store them as sources
    for txn in balance_transactions.auto_paging_iter():
        if txn.type in ["charge", "payment"] and frappe.db.exists("Stripe Transaction", txn.source):
            charge_data = get_charge_details(txn.source, api_key)
            charge_remark = f'Updated {doc.created.strftime("%B %d, %Y")} through payout {doc.name}.'
            sources.append({
                "source_id": txn.source,
                "net_amount": txn.net,
                "currency": txn.currency,
                "fee_details": txn.fee_details,
                "merchant_payment": frappe.db.exists("Merchant Payment", {"source": txn.source})
            })

            if charge_data:
                create_update_stripe_transaction(charge_data, api_key, remark=charge_remark, payout=doc.name)
    
    # total the charges, stripe_fees, refunds and adjustments         
    for txn in balance_transactions.auto_paging_iter():
        if txn.type in ["charge", "payment"] and frappe.db.exists("Stripe Transaction", txn.source):
            charges = charges + txn.net
            
        if txn.type == "stripe_fee":
            stripe_fees = stripe_fees + txn.net
            
        if txn.type == "refund":
            refunds = refunds + txn.net
            
        if txn.type == "adjustment":
            adjustments = adjustments + txn.net
            
    total = charges + stripe_fees

    # if there is a minimum balance, no notification will be sent
    # refunds and adjustments are not handled at the moment, error message will be sent via email
    if (refunds or adjustments or (Decimal(total) / Decimal('100') != Decimal(str(doc.amount)))):
        if not minimum_balance:
            notify_error_to_user(
                doc.name,
                charges/100,
                stripe_fees/100,
                refunds/100,
                adjustments/100,
                total/100,
                doc.amount,
                True if (refunds or adjustments) else False
            )
        else:
            notify_minimum_balance_error(
                doc.name,
                doc.amount,
                minimum_balance
            )

        return None, None

    return sources, stripe_fees

def create_update_merchant_payment(stripe_transaction, metadata, api_key):
    mp_doc_name = frappe.db.exists("Merchant Payment", {"source": stripe_transaction.stripe_transaction_id})
    
    if not mp_doc_name:
        mp_doc = frappe.new_doc("Merchant Payment")

    else:
        mp_doc = frappe.get_doc("Merchant Payment", mp_doc_name)

    # set initial values -> for pending transactions
    mp_doc.merchant = "Stripe"
    mp_doc.source = stripe_transaction.stripe_transaction_id
    mp_doc.payment_status = stripe_transaction.status
    mp_doc.stripe_status = "Failed" if mp_doc.payment_status == "failed" else ""
    mp_doc.is_available_for_payout = not mp_doc.stripe_status == "Failed"
    mp_doc.merchant_fee = 0.00
    mp_doc.gross_amount = 0.00
    mp_doc.net_amount = 0.00

    is_single_payment = metadata and metadata.get("doctype") and metadata.get("docname")
    
    if is_single_payment:
        mp_doc.customer = frappe.db.get_value(metadata.get("doctype"), metadata.get("docname"), "customer")
        if metadata.get("doctype") == "Sales Order":
            mp_doc.associated_sales_order = metadata.get("docname")

        if metadata.get("doctype") == "Sales Invoice":
            mp_doc.associated_sales_invoice = metadata.get("docname")
                
    # update fields if balance transaction is made
    balance_transaction = get_balance_transaction_details(stripe_transaction.balance_transaction, api_key)

    if balance_transaction:
        mp_doc.merchant_transaction_id = balance_transaction.get("id")
        mp_doc.merchant_fee = balance_transaction.get("fee") / 100
        mp_doc.gross_amount = balance_transaction.get("amount") / 100
        mp_doc.net_amount = balance_transaction.get("net") / 100
        mp_doc.payment_status = stripe_transaction.status
        mp_doc.stripe_status = "Failed" if mp_doc.payment_status == "failed" else balance_transaction.get("status").title()
        mp_doc.failure_reason = stripe_transaction.failure_message
        mp_doc.created = datetime.datetime.fromtimestamp(balance_transaction.get("created"))
        mp_doc.available_on = datetime.datetime.fromtimestamp(balance_transaction.get("available_on"))
        mp_doc.associated_payment_request = None

        if is_single_payment:
            prs = frappe.db.get_all(
                "Payment Request", 
                filters={
                    "reference_name": metadata.get("docname"),
                    "docstatus": ["!=", 2],
                    "outstanding_amount": [">", 0]
                },
                fields=["name", "outstanding_amount"]
            )

            if len(prs) == 1:
                mp_doc.associated_payment_request = frappe.db.exists("Payment Request", { "reference_name": metadata.get("docname") })

            elif len(prs) > 1:
                for pr in prs:
                    if float(pr['outstanding_amount']) == float(mp_doc.gross_amount):
                        mp_doc.associated_payment_request = pr['name']

            mp_doc.associated_payment_request = mp_doc.associated_payment_request or frappe.db.get_value(
                "Payment Request",
                filters={
                    "reference_name": metadata.get("docname")
                },
                fieldname="name",
                order_by="creation desc"
            )
        
    try:
        mp_doc.flags.ignore_permissions = True
        mp_doc.save()

    except TimestampMismatchError:
        pass

    except Exception as e:
        frappe.log_error(frappe.get_traceback(), _("Error Saving Merchant Payment Document"))

    # notify user payment once merchnt payment doc is created
    if frappe.db.exists("Merchant Payment", mp_doc.name):
        notify_user(merchant_payment=mp_doc)
            
    return mp_doc

def notify_user_failed_payment(merchant_payment):
    recipients = frappe.db.get_single_value("Stripe Plus Settings", "notification_recipients")
    subject = _("Encountered a failed payment from {customer}").format(customer=merchant_payment.customer)
    reference_name = merchant_payment.source and f"{merchant_payment.source}_failed"
    
    # check if email has already been sent
    if (frappe.db.exists("Email Queue", {"reference_name": merchant_payment.source + "_failed"}) or frappe.db.exists("Email Queue", {"reference_name": merchant_payment.source})):
        return
    
    frappe.sendmail(
        recipients=recipients.split(),
        subject=subject,
        message=generate_realtime_notification_email_message_failed(
            title=_("The payment from {customer} didn't go through.").format(customer=merchant_payment.customer),
            description=_("More information about this payment is shown below."),
            merchant_payment=merchant_payment
        ),
        reference_doctype="Stripe Transaction",
        reference_name=reference_name,
        now=True
    )

def create_sales_invoice(sales_order, merchant_payment):
    # get the authorized user
    user_to_authorize = frappe.db.get_single_value("Stripe Plus Settings", "user_to_authorize")

     # check if authorized user is set
    if not user_to_authorize:
        return

    # check if do_not_create_invoice is disabled 
    if frappe.db.get_value("Payment Request", merchant_payment.associated_payment_request, "do_not_create_invoice"):
        return

    # check if sales order was already paid
    if frappe.db.get_value("Sales Order", sales_order, "per_billed") != 0:
        return
            
    frappe.set_user(user_to_authorize)
    si_doc = make_sales_invoice(sales_order)
    si_meta = frappe.get_meta("Sales Invoice")
    update_stock_field = next((f for f in si_meta.fields if f.fieldname == "update_stock"), None)
    update_stock = 0

    if update_stock_field:
        update_stock = update_stock_field.default
        
    si_doc.update_stock = update_stock
    
    try:
        si_doc.flags.ignore_permissions = True
        si_doc.save()
        si_doc.submit()

    except Exception as e:
        frappe.log_error(frappe.get_traceback(), _("Error Saving Sales Invoice Document"))
    
    # update Merchant Payment doc
    try:
        merchant_payment.associated_sales_invoice = si_doc.name
        merchant_payment.save()

    except TimestampMismatchError:
        pass

    except Exception as e:
        frappe.log_error(frappe.get_traceback(), _("Error Saving Merchant Payment Document"))

def create_payment_entry(merchant_payment, display_errors=False):
    payment_intent = frappe.get_value("Stripe Transaction", merchant_payment.source, "payment_intent")
    payment_entry = frappe.db.exists("Payment Entry", {'reference_no': payment_intent, 'docstatus': ["!=", 2]})

    if payment_entry:
        if display_errors:
            merchant_payment.associated_payment_entry = payment_entry
            merchant_payment.save()
            
            frappe.msgprint(
                _("A Payment Entry already exists for this transaction: {payment_entry} and was automatically linked ")
                .format(
                    payment_entry=f'<a href="{get_url_to_form("Payment Entry", payment_entry)}">{payment_entry}</a>'
                )
            )
        return
    
    user_to_authorize = frappe.db.get_single_value("Stripe Plus Settings", "user_to_authorize")

    # check if authorized user is set
    if not user_to_authorize:
        if display_errors:
            frappe.throw(
                _("Couldn't proceed with the creation of Payment Entry as the Authorized User is not set in {stripe_plus_settings}")
                .format(
                    stripe_plus_settings=f'<a href="{get_url_to_form("Stripe Plus Settings", "Stripe Plus Settings")}">Stripe Plus Settings</a>'
                )
            )
            frappe.throw(_("Can't proceed with creation as Authorized User is not set in Stripe Plus Settings").format(payment_entry=payment_entry))
        return

    # do_not_create_invoice = frappe.db.get_value("Payment Request", merchant_payment.associated_payment_request, "do_not_create_invoice")
    
    # # check if payment entry already exists
    # fully_paid = False
    # payment_total = 0

    # if do_not_create_invoice:
    #     transaction_total = frappe.db.get_value("Sales Order", merchant_payment.associated_sales_order, "grand_total")
    #     payments = frappe.db.get_all("Payment Entry Reference", filters={"reference_name": merchant_payment.associated_sales_order}, pluck="parent")

    # else:
    #     transaction_total = frappe.db.get_value("Sales Invoice", merchant_payment.associated_sales_invoice, "grand_total")
    #     payments = frappe.db.get_all("Payment Entry Reference", filters={"reference_name": merchant_payment.associated_sales_invoice}, pluck="parent")

    # for payment in payments:
    #     payment_total = payment_total + frappe.db.get_value("Payment Entry", payment, "total_allocated_amount")

    # fully_paid = transaction_total == payment_total

    # if fully_paid:
    #     return
    
    frappe.set_user(user_to_authorize)

    # get the Payment Request doc and fetch the cost_center from settings
    pr_doc = frappe.get_doc("Payment Request", merchant_payment.associated_payment_request)
    cost_center = frappe.db.get_single_value("Stripe Plus Settings", "merchant_fee_cost_center")

    # reference the invoice instead of sales order if do_not_create_invoice is disabled
    if not frappe.db.get_value("Payment Request", merchant_payment.associated_payment_request, "do_not_create_invoice"):
        pr_doc.reference_doctype = "Sales Invoice"
        pr_doc.reference_name = merchant_payment.associated_sales_invoice

        si_doc = frappe.get_doc("Sales Invoice", merchant_payment.associated_sales_invoice) # get the invoice
        si_items_with_cost_center = [item for item in si_doc.items if item.cost_center] # find the items in the invoice with cost center
        max_si_item = max(si_items_with_cost_center, key=lambda item: item.net_amount) if si_items_with_cost_center else None # find the highest amount in the list
        cost_center = max_si_item.cost_center if max_si_item.cost_center else frappe.db.get_single_value("Stripe Plus Settings", "merchant_fee_cost_center")

    pe_doc = pr_doc.create_payment_entry(submit=False)
    
    # sets the actual amount paid by the user
    for index, reference in enumerate(pe_doc.references):
        if reference.reference_name == pr_doc.reference_name:
            pe_doc.references[index].allocated_amount = merchant_payment.gross_amount
            
    pe_doc.mode_of_payment = frappe.get_value("Payment Request", merchant_payment.associated_payment_request, "mode_of_payment") 
    pe_doc.reference_no = payment_intent
    pe_doc.paid_amount = merchant_payment.net_amount

    # apply Merchant Payment as deduction
    pe_doc.append("deductions", {
        "account": frappe.db.get_single_value("Stripe Plus Settings", "merchant_fee_account"),
        "cost_center": cost_center,
        "amount": merchant_payment.merchant_fee,
        "description": merchant_payment.name,
    })
    
    # set the bank account
    if not pe_doc.bank_account and get_bank_account_for_payment_entry(pe_doc.payment_type, pe_doc.paid_from, pe_doc.paid_to, as_dict=False):
        pe_doc.bank_account = get_bank_account_for_payment_entry(pe_doc.payment_type, pe_doc.paid_from, pe_doc.paid_to, as_dict=False)

    try:
        pe_doc.save(ignore_permissions=True)

    except TimestampMismatchError:
        pass

    except Exception as e:
        notify_error_to_user_merchant_payment(
            merchant_payment.name,
            _("The Payment Entry creation failed."),
            frappe.get_traceback()
        )
        frappe.log_error(frappe.get_traceback(), _("Error Saving Payment Entry Document"))

        if display_errors:
            frappe.throw(frappe.get_traceback())
    
    # update Merchant Payment doc
    try:
        merchant_payment.associated_payment_entry = pe_doc.name
        merchant_payment.save()

    except TimestampMismatchError:
        pass

    except Exception as e:
        notify_error_to_user_merchant_payment(
            merchant_payment.name,
            _("The Payment Entry association failed."),
            frappe.get_traceback()
        )
        frappe.log_error(frappe.get_traceback(), _("Error Saving Merchant Payment Document"))

        if display_errors:
            frappe.throw(frappe.get_traceback())
        
    # submit Payment Entry doc according to settings
    if frappe.db.get_single_value("Stripe Plus Settings", "auto_submit_payment"):
        try:
            pe_doc.submit() 

        except Exception as e:
            frappe.log_error(frappe.get_traceback(), _("Error Submitting Payment Entry Document"))

        if display_errors:
            frappe.throw(frappe.get_traceback())

    return pe_doc.name
             
def create_journal_entry(payout, sources=None, stripe_fees=None):
    user_to_authorize = frappe.db.get_single_value("Stripe Plus Settings", "user_to_authorize")

    # check if authorized user is set
    if not user_to_authorize:
        return

    # check if payout already exists
    if frappe.db.exists("Journal Entry", {"cheque_no": payout.name}):
        return

    # check if payout destination is set
    if not frappe.db.exists("Stripe Plus Settings Payout Account", {"payout_account": payout.destination}):
        return

    # check if sources is not empty
    if not sources:
        return

    frappe.set_user(user_to_authorize)
    # loop through the sources to create journal entry
    for index, source in enumerate(sources):
        if source.get('merchant_payment'):
            associated_subscription = frappe.db.get_value("Merchant Payment", source.get('merchant_payment'), "associated_subscription")
            default_credit_account = frappe.db.get_single_value("Stripe Plus Settings", "credit_account")

            if associated_subscription:
                credit_account = frappe.db.get_value(
                    "Subscription",
                    associated_subscription,
                    "account"
                ) or default_credit_account

            else:
                # fetch the credit_account and credit_bank_account using Payment Request
                credit_account = frappe.db.get_value(
                    "Payment Request",
                    frappe.db.get_value("Merchant Payment", source.get('merchant_payment'), "associated_payment_request"),
                    "payment_account"
                ) or default_credit_account

            if not default_credit_account:
                frappe.log_error("The default credit account is not set in Stripe Plus Settings", "Error Creating Journal Entry")
                frappe.throw("Error Creating Journal Entry")

            credit_bank_account = frappe.db.get_value("Bank Account", {"account": credit_account}, "name")

    # fetch matching debit_account from settings; otherwise use default
    debit_accounts_name = frappe.db.exists("Stripe Plus Settings Payout Account", {"payout_account": payout.destination})

    if not debit_accounts_name:
        debit_accounts_name = frappe.db.exists("Stripe Plus Settings Payout Account", {"is_default_payout_account": True})

    je_doc = frappe.new_doc("Journal Entry")
    je_doc.entry_type = "Journal Entry"
    je_doc.posting_date = today()
    je_doc.cheque_no = payout.name
    je_doc.cheque_date = payout.created

    # add credit row if there are stripe fees
    if stripe_fees:
        stripe_fee_account = frappe.db.get_single_value("Stripe Plus Settings", "merchant_fee_account")
        stripe_fee_cost_center = frappe.db.get_single_value("Stripe Plus Settings", "merchant_fee_cost_center")

        je_doc.append("accounts", {
            "account": stripe_fee_account,
            "bank_account": get_bank_account_for_payment_entry("Receive", stripe_fee_account, stripe_fee_account, as_dict=False),
            "debit_in_account_currency": abs(stripe_fees),
            "cost_center": stripe_fee_cost_center
        })

    # fill credit row
    je_doc.append("accounts", {
        "account": credit_account,
        "bank_account": credit_bank_account,
        "credit_in_account_currency": abs(payout.amount) + abs(stripe_fees)
    })

    # fill debit row
    je_doc.append("accounts", {
        "account": frappe.db.get_value("Stripe Plus Settings Payout Account", debit_accounts_name, "erp_account"),
        "bank_account": frappe.db.get_value("Stripe Plus Settings Payout Account", debit_accounts_name, "erp_bank_account"),
        "debit_in_account_currency": abs(payout.amount)
    })
    
    try:
        je_doc.save()

    except Exception as e:
        frappe.log_error(frappe.get_traceback(), _("Error Saving Journal Entry Document"))

    # submit according to settings
    if frappe.db.get_single_value("Stripe Plus Settings", "auto_submit_journal"):
        try:
            je_doc.submit() 

        except Exception as e:
            frappe.log_error(frappe.get_traceback(), _("Error Submitting Journal Entry Document"))

    return je_doc

def get_charge_details(id, api_key):
    # get Charge object
    if not (id and api_key):
        return
    
    stripe.api_key = api_key

    try:
        charge = stripe.Charge.retrieve(id)
        return charge
    
    except Exception as e:
        frappe.log_error(frappe.get_traceback(), _("Error getting Charge Details"))
        return None

def get_balance_transaction_details(id, api_key):
    # get Balance Transaction object 
    if not (id and api_key):
        return
    
    stripe.api_key = api_key

    try:
        balance_transaction = stripe.BalanceTransaction.retrieve(id)
        return balance_transaction
    
    except Exception as e:
        return {"Error getting Balance Transaction Details": str(e)}, 403

# send an error email to user if journal entry creation fails  
def notify_error_to_user(
        payout_id,
        charges,
        stripe_fees,
        refunds,
        adjustments,
        total,
        stripe_total,
        has_refunds_or_adjusments
    ):
    recipients = frappe.db.get_single_value("Stripe Plus Settings", "notification_recipients")
    
    if not recipients:
        return
    
    if frappe.db.exists("Email Queue", {"reference_doctype": "Stripe Payout", "reference_name": payout_id}):
        return

    message = frappe.render_template(
        "erpusa/templates/html/journal_entry_errors.html", {
            "payout_id": payout_id,
            "payout_url": get_url_to_form("Stripe Payout", payout_id),
            "charges": charges,
            "stripe_fees": stripe_fees,
            "refunds": refunds,
            "adjustments": adjustments,
            "total": total,
            "stripe_total": stripe_total,
            "has_refunds_or_adjustments": has_refunds_or_adjusments
        }
    )
    
    frappe.sendmail(
        recipients=recipients.split(),
        subject=_("Stripe Payout Journal Entry failed"),
        message=message,
        reference_doctype="Stripe Payout",
        reference_name=payout_id,
        now=True
    )

def notify_minimum_balance_error(
        payout_id,
        stripe_total,
        minimum_balance
    ):
    recipients = frappe.db.get_single_value("Stripe Plus Settings", "notification_recipients")
    
    if not recipients:
        return

    reference_name = payout_id + "_minimum_balance"
    
    if frappe.db.exists("Email Queue", {"reference_doctype": "Stripe Payout", "reference_name": reference_name}):
        return

    message = frappe.render_template(
        "erpusa/templates/html/minimum_balance_error.html", {
            "payout_id": payout_id,
            "payout_url": get_url_to_form("Stripe Payout", payout_id),
            "stripe_total": stripe_total,
            "minimum_balance": minimum_balance
        }
    )
    
    frappe.sendmail(
        recipients=recipients.split(),
        subject=_("Stripe Payout Journal Entry failed"),
        message=message,
        reference_doctype="Stripe Payout",
        reference_name=reference_name,
        now=True
    )

def generate_realtime_notification_email_message(title, description, merchant_payment):
    return frappe.render_template(
        "erpusa/templates/html/realtime.html",
        {
            "title": title,
            "description": description,
            "id": merchant_payment.name,
            "form_url": get_url_to_form(merchant_payment.doctype, merchant_payment.name),
            "merchant": merchant_payment.merchant,
            "merchant_transaction_id": merchant_payment.merchant_transaction_id,
            "customer": merchant_payment.customer,
            "gross_amount": fmt_money(merchant_payment.gross_amount)
        },
    )

def generate_realtime_notification_email_message_failed(title, description, merchant_payment):
    return frappe.render_template(
        "erpusa/templates/html/realtime_failed.html",
        {
            "title": title,
            "description": description,
            "id": merchant_payment.name,
            "form_url": get_url_to_form(merchant_payment.doctype, merchant_payment.name),
            "customer": merchant_payment.customer,
            "failure_reason": merchant_payment.failure_reason,
            "gross_amount": fmt_money(merchant_payment.gross_amount)
        },
    )


def notify_error_to_user_merchant_payment(merchant_payment_name, summary, error_message):
    # check if merchant payment doc is in database
    if not frappe.db.exists("Merchant Payment", merchant_payment_name):
        return
    
    # check if recipients in settings is set
    recipients = frappe.db.get_single_value("Stripe Plus Settings", "notification_recipients")
    if not recipients:
        return
    
    # check if email has already been sent
    reference_name = merchant_payment_name + "_error_" + now()
    if frappe.db.exists("Email Queue", {"reference_doctype": "Merchant Payment", "reference_name": reference_name}):
        return
        
    message = frappe.render_template(
        "erpusa/templates/html/merchant_payment_errors.html",
        {
            "merchant_payment": merchant_payment_name,
            "summary": summary,
            "error_message": error_message
        },
    )

    frappe.sendmail(
        recipients=recipients.split(),
        subject=_("Merchant Payment failed"),
        message=message,
        reference_doctype="Merchant Payment",
        reference_name=reference_name,
        now=True
    )


def notify_user(merchant_payment):
    # check if realtime notifications is enabled
    if not (frappe.db.get_single_value("Stripe Plus Settings", "turn_on_email_notifications") and frappe.db.get_single_value("Stripe Plus Settings", "notification_method") == "Realtime"):
        return

    recipients = frappe.db.get_single_value("Stripe Plus Settings", "notification_recipients")
    subject = f"Received {fmt_money(merchant_payment.gross_amount)} from {merchant_payment.customer}"
    reference_name = merchant_payment.source and f"{merchant_payment.source}_notification"
    
    # check if email has already been sent
    if (frappe.db.exists("Email Queue", {"reference_name": merchant_payment.source + "_notification"}) or frappe.db.exists("Email Queue", {"reference_name": merchant_payment.source})):
        return
    
    frappe.sendmail(
        recipients=recipients.split(),
        subject=subject,
        message=generate_realtime_notification_email_message(
            title=f"{merchant_payment.customer} sent {fmt_money(merchant_payment.gross_amount)}",
            description=_("More information about this payment is shown below."),
            merchant_payment=merchant_payment
        ),
        reference_doctype="Stripe Transaction",
        reference_name=reference_name,
        now=True
    )