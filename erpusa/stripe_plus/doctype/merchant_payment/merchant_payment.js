// Copyright (c) 2025, VolksWagner and contributors
// For license information, please see license.txt

const states = {
      'Pending': "blue",
      'Available': "green",
      'Failed': "red"
}

frappe.ui.form.on("Merchant Payment", {
	refresh(frm) {
            frm.set_intro(
            __("Notice: Card and online payments are processed instantly, while ACH Debit Cards (us_bank_account) may take 3-5 business days."), "yellow"
            )
            frm.events.add_retry_pe_button(frm);
            frm.events.add_update_transaction_details_button(frm);
	},

      add_retry_pe_button(frm) {
            if (!frm.is_new() && !frm.doc.associated_payment_entry && frm.doc.associated_sales_invoice) {
                  const retry_pe = () => {
                        frm.call({
                              method: "retry_payment_entry",
                              freeze: true,
                              freeze_message: __("Retrying PE"),
                              doc: frm.doc
                        }).then((response) => {
                              console.log(response)
                              frm.reload_doc();
                              frm.scroll_to_field("associated_payment_entry");
                        });
                  }
                  
                  frm.add_custom_button(__("Retry PE"), function() { 
                        retry_pe();
                  });
                  $('[data-label="Retry%20PE"]')
                  .attr("title", "Retry Payment Entry")
                  .attr("data-toggle", "tooltip")
                  .tooltip();
            }
      },
      

      add_update_transaction_details_button(frm) {
            if (frm.doc.source && frm.associated_payment_request) {
                  frm.add_custom_button(__("Update Transaction Details"), function() { 
                        frm.call({
                              method: "update_transaction_details",
                              freeze: true,
                              freeze_message: __("Updating Transaction"),
                              doc: frm.doc
                        }).then((response) => {
                              if (response.message)  {
                                    frm.reload_doc();
                              }
                        });
                  });
                  $('[data-label="Update%20Transaction%20Details"]')
                  .attr("title", "Update Transaction from Stripe")
                  .attr("data-toggle", "tooltip")
                  .tooltip();
            }
      }
});
