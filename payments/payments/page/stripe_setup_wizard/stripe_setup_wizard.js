//// Neoffice — added file (no upstream equivalent). The Stripe setup page, on the layout of the Payrexx and Wallee ones
//// (public/js/provider_setup_page.js): the two keys, « Connect », and what Neoffice prepared.

frappe.pages["stripe-setup-wizard"].on_page_load = function (wrapper) {
	frappe.require("/assets/payments/js/provider_setup_page.js", () => {
		new payments.setup.Page(wrapper, stripe_setup_config());
	});
};

// The shop has a screen of its own for its ways to pay (hook `payments_shop_screen`): the card is switched on there.
function shop_switch(row) {
	const label = row.screen.on ? __("See the ways to pay of the shop") : __("Offer the card in the shop");
	return {
		pill: row.screen.on ? __("Offered") : __("Not offered"),
		html: `<a href="${payments.setup.esc(row.screen.url)}">${payments.setup.esc(label)}</a>`,
	};
}

function stripe_setup_config() {
	const esc = payments.setup.esc;
	const ok_or = (row, yes, no) => (row.state === "ok" ? yes : no);

	return {
		title: "Stripe",
		subtitle: __("Cards and TWINT online: your shop, your invoices and the down payments of appointments."),
		method: "payments.api.stripe_setup",
		fields: [
			{
				fieldname: "publishable_key",
				fieldtype: "Data",
				label: __("Publishable key"),
				description: __("In Stripe: Developers › API keys. It begins with « pk_ »."),
			},
			{
				fieldname: "secret_key",
				fieldtype: "Password",
				label: __("Secret key"),
				description: __("On the same page. It begins with « sk_ »."),
			},
		],

		secret_field: "secret_key",
		fill_fields(status, page) {
			const p = status.provider;
			if (!p) return;
			const { publishable_key, secret_key } = page.fields;
			if (!publishable_key.get_value() && p.publishable_key) publishable_key.set_value(p.publishable_key);
			if (p.has_key) payments.setup.show_stored(secret_key, status);
		},

		links() {
			return [["https://dashboard.stripe.com/apikeys", __("Open my Stripe account")]];
		},

		rows: {
			account: {
				label: __("Account"),
				text: (row, status) => {
					if (row.state === "ok") return { pill: __("Connected"), detail: "" };
					return {
						pill: __("To connect"),
						detail: status.provider ? __("The keys of your shop are here: « Connect » is enough.") : "",
					};
				},
			},
			accounting: {
				label: __("Accounting"),
				text: (row) => ({ pill: ok_or(row, __("Ready"), __("To prepare")), detail: row.detail }),
			},
			online: {
				label: __("Down payments and invoices"),
				text: (row) => ({
					pill: ok_or(row, __("Ready"), __("To prepare")),
					detail: __("Paid on a page of your site. A cancelled appointment is given back by itself."),
				}),
			},
			twint: {
				label: "TWINT",
				text: (row, status) => {
					const settings = `<a href="/app/payment-settings">${esc(__("Change it in Payment settings"))}</a>`;
					if (row.state === "ok")
						return { pill: __("In place"), html: `${esc(__("Beside the card, on the same page."))} ${settings}` };
					if (row.state === "elsewhere")
						return {
							pill: __("With {0}", [row.detail]),
							html: `${esc(__("Stripe's page then asks for the card only."))} ${settings}`,
						};
					if (row.state === "off") return { pill: __("Not offered"), html: settings };
					if (row.state === "unknown")
						return { pill: __("Unknown"), detail: __("Stripe did not say whether your account takes it.") };
					if (!(status.provider && status.provider.connected)) return { pill: __("To prepare"), detail: "" };
					return {
						pill: __("Not switched on"),
						html: `<a href="https://dashboard.stripe.com/settings/payment_methods" target="_blank" rel="noopener">${esc(
							__("Switch it on in your Stripe account")
						)} ↗</a> ${esc(__("Once Stripe has accepted it, it appears here by itself."))}`,
					};
				},
			},
			shop: {
				label: __("Online shop"),
				text: (row, status) => {
					if (row.screen && status.provider && status.provider.connected) return shop_switch(row);
					if (row.state !== "ok") return { pill: __("To prepare"), detail: "" };
					return {
						pill: __("Ready to choose"),
						html: `<a href="/app/payment-settings">${esc(__("Choose what it takes in Payment settings"))}</a>`,
					};
				},
			},
			webhook: {
				label: __("Instant confirmations"),
				text: (row) => {
					if (row.state === "ok")
						return { pill: __("In place"), detail: __("Set up by Neoffice at Stripe: nothing to copy.") };
					if (row.state === "error") return { pill: __("Not in place"), detail: row.detail };
					return { pill: __("To prepare"), detail: __("Set up by Neoffice at « Connect ».") };
				},
			},
		},

		mode_text(state) {
			return {
				live: __("Production — payments are real"),
				test: __("Test mode — no real payment"),
				unknown: __("Not connected yet"),
			}[state];
		},

		mode_help(status) {
			return `
				<p>${esc(__("Stripe has two pairs of keys: with the test keys no payment is real, with the live keys every payment is."))}</p>
				<p style="margin-top:12px"><b>${esc(__("Going to production"))}</b></p>
				<ol>
					<li>${esc(__("In Stripe: activate your account, then copy its two live keys (« pk_live_ » and « sk_live_ »)."))}</li>
					<li>${esc(__("Here: paste them and « Connect ». The next payments are real."))}</li>
				</ol>
				<div class="ps-note">${esc(this.mode_text(status.mode || "unknown"))}</div>`;
		},

		mode_action() {
			return { label: __("Close"), run: () => {} };
		},

		panels(status) {
			const hook = (status.rows || []).find((r) => r.key === "webhook") || {};
			if (hook.state !== "error") return "";
			return `
				<div class="ps-card">
					<div class="ps-head"><span class="ps-num">↯</span><h3>${esc(__("Instant confirmations are not in place"))}</h3></div>
					<p class="ps-detail" style="margin:0">${esc(hook.detail || "")}</p>
					<p class="ps-detail" style="margin:0">${esc(__("Meanwhile Neoffice asks Stripe every five minutes: payments are still recorded."))}</p>
					<div class="ps-actions"><button class="btn btn-primary btn-sm" data-action="retry-webhook">${esc(__("Try again"))}</button></div>
				</div>`;
		},

		actions(status) {
			if (!(status.provider && status.provider.connected)) return "";
			return `<a class="btn btn-primary btn-sm" href="/app/payment-settings">${esc(__("Who takes what"))}</a>`;
		},

		async on_action(action, page) {
			if (action === "retry-webhook") await page.run("setup_webhook");
		},
	};
}
