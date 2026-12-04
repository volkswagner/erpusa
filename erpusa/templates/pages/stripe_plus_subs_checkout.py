# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and Contributors
# License: MIT. See LICENSE

import frappe
from frappe import _
import stripe
import json
from payments.templates.pages.stripe_checkout import get_api_key
from payments.payment_gateways.doctype.stripe_settings.stripe_settings import (get_gateway_controller)
from erpusa.stripe_plus.doctype.stripe_plus_settings.stripe_plus_settings import get_api_key_secret
from urllib.parse import urlencode
from frappe.utils import getdate, today
import datetime

no_cache = 1

def get_context(context):
    if frappe.form_dict:
        context.gateway_controller = get_gateway_controller(
            "Subscription", frappe.form_dict["subscription_name"], frappe.form_dict["payment_gateway"]
        )
        context.publishable_key = get_api_key("Subscription", context.gateway_controller)
        context.subscription = frappe.form_dict["subscription_name"]
        subscription_details = frappe.db.get_value("Subscription", context.subscription, ["friendly_name", "status", "stripe_subscription_id", "stripe_subscription_status"], as_dict=True)
        context.subscription_display_name = subscription_details["friendly_name"] or context.subscription
        context.autocharge_method = frappe.db.get_value("Subscription", context.subscription, "autocharge_method")
        context.customer = frappe.form_dict["customer"]
        context.payment_configuration = frappe.form_dict["payment_configuration"]
        context.plans = [{'cost': frappe.db.get_value("Subscription Plan", sp.plan, "cost"), 'qty': sp.qty, 'plan': sp.plan} for sp in frappe.db.get_all("Subscription Plan Detail", filters={"parent": context.subscription}, fields=["plan", "qty"])]
        settings_company = frappe.db.get_single_value("Stripe Plus Settings", "payment_page_company_name")
        settings_header_image = frappe.db.get_single_value("Stripe Plus Settings", "payment_page_company_logo")

        if settings_company:
            context.company = settings_company

        else: 
            context.company = frappe.db.get_value(context.reference_doctype, context.reference_docname, "company")

        if settings_company and settings_header_image:
            context.header_image = settings_header_image

        else:
            context.header_image = frappe.db.get_value("Company", context.company, "company_logo")
        
        if subscription_details["status"] == "Cancelled":
            frappe.redirect_to_message(
                _("Subscription is no longer active.").format(context.subscription),
                _("Subscription <b>{}</b> was cancelled. If you believe this is a mistake, please contact {}.").format(context.subscription_display_name, context.company),
            )
            frappe.local.flags.redirect_location = frappe.local.response.location
            raise frappe.Redirect
        
        if subscription_details["stripe_subscription_id"]:
            frappe.redirect_to_message(
                _("Payment has already been initiated.").format(context.subscription_display_name),
                _("Subscription <b>{}</b> is already {}. Thank you for your business!").format(context.subscription, subscription_details["stripe_subscription_status"].lower()),
            )
            frappe.local.flags.redirect_location = frappe.local.response.location
            raise frappe.Redirect


@frappe.whitelist(allow_guest=True)
def create_checkout_session(data):
    stripe.api_key = get_api_key_secret(data.get("gateway_controller"))
    subscription_name = data.get('subscription')
    subscription_details = frappe.db.get_value("Subscription", subscription_name, ["payment_gateway", "autocharge_method", "start_date"], as_dict=True)
    line_items = []
    return_url_params = {
        'subscription_name': subscription_name,
        'payment_gateway': subscription_details.get("payment_gateway")
    }
    
    for subscription_plan in frappe.db.get_all("Subscription Plan Detail", filters={"parent": data.get("subscription")}, fields=["plan", "qty"]):
        line_items.append({
            'price': frappe.db.get_value("Subscription Plan", subscription_plan.plan, "stripe_price_id"),
            'quantity': subscription_plan.qty
        })

    if subscription_details.get("autocharge_method") != "Setup Intent":
        subscription_data = {
            "metadata": {
                "erp_subscription_name": data.get("subscription")
            }
        }

        if getdate(subscription_details.get("start_date")) > getdate(today()):
            subscription_data['trial_end'] = int((datetime.datetime.combine(subscription_details.get("start_date"), datetime.time())).timestamp())

        try:
            session = stripe.checkout.Session.create(
                ui_mode = "embedded",
                mode="subscription",
                customer=frappe.db.get_value("Customer", data.get("customer"), "stripe_customer_id"),
                line_items=line_items,
                subscription_data=subscription_data,
                return_url=f"{frappe.utils.get_url()}/stripe_plus_subs_return?session_id={{CHECKOUT_SESSION_ID}}&{urlencode(return_url_params)}",
                payment_method_configuration=frappe.db.get_value("Stripe Payment Method Configuration", data.get("payment_configuration"), "stripe_configuration_id"),
                saved_payment_method_options={
                    'payment_method_save': "enabled",
                    'payment_method_remove': "enabled"
                }
            )
            
        except Exception as e:
            return str(e)
    else:
        try:
            session = stripe.checkout.Session.create(
                ui_mode = "embedded",
                mode="setup",
                currency='usd',
                customer=frappe.db.get_value("Customer", data.get("customer"), "stripe_customer_id"),
                setup_intent_data={
                    "metadata": {
                        "erp_subscription_name": subscription_name
                    }
                },
                return_url=f"{frappe.utils.get_url()}/stripe_plus_subs_return?session_id={{CHECKOUT_SESSION_ID}}&{urlencode(return_url_params)}",
                payment_method_configuration=frappe.db.get_value("Stripe Payment Method Configuration", data.get("payment_configuration"), "stripe_configuration_id")
            )
            
        except Exception as e:
            return str(e)
    
    if frappe.db.exists("Subscription", subscription_name):
        frappe.db.set_value("Subscription", subscription_name, "stripe_session_id", session['id'])
    
    return {"clientSecret": session['client_secret']}

@frappe.whitelist(allow_guest=True)
def create_fetch_checkout_session():
    data = json.loads(frappe.request.data)
    stripe.api_key = get_api_key_secret(data.get('gateway_controller'))

    # check if intent has already been made
    stripe_session_id = frappe.db.get_value("Subscription", data.get('request_name'), "stripe_session_id")

    if stripe_session_id:
        try:
            checkout = stripe.checkout.Session.retrieve(stripe_session_id)

            if checkout['status'] != "complete":
                return create_checkout_session(data)
                
            else:
                return {
                    "clientSecret": checkout['client_secret'],
                    "redirect": ""
                }
            
        except Exception as e:
            return {"error": str(e)}, 403
        
    else:
        
        return create_checkout_session(data)

@frappe.whitelist(allow_guest=True)
def get_session_status(session_id, gateway_controller):
    stripe.api_key = get_api_key_secret(gateway_controller)
    
    session = stripe.checkout.Session.retrieve(session_id)

    return session.status
