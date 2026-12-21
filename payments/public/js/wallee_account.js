//// Neoffice — added file (no upstream equivalent). The Wallee page before the page: a merchant who has no
//// access to paste opens its payment account here (Jérémy, 2026-12-21: « three clicks »): the offer, the
//// application the ERP has already filled, the signature at Wallee, then the account set up on its own. What is
//// shown is what payments/api/wallee_account.py says; the page where one pastes one's own access is
//// provider_setup_page.js, unchanged, and is what everyone sees while no account can be opened.

frappe.provide("payments.setup");

payments.setup.account_style_once = function () {
	if (document.getElementById("ps-account-style")) return;
	const css = `
	.ps-setup .wa-lead { margin: 0; font-family: var(--font-display, Forum, serif); font-weight: 400; font-size: 29px; line-height: 1.15; }
	.ps-setup .wa-facts { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 18px 24px; margin: 4px 0 6px; }
	.ps-setup .wa-facts b { display: block; font-family: var(--font-display, Forum, serif); font-weight: 400; font-size: 32px; line-height: 1.1; }
	.ps-setup .wa-facts span { color: var(--text-muted); font-size: 14.5px; }
	.ps-setup .wa-quiet { background: none; border: 0; padding: 6px 4px; color: var(--text-muted); font-weight: 600; text-decoration: underline; text-underline-offset: 3px; }
	.ps-setup .wa-quiet:hover { color: var(--text-color); }
	.ps-setup .wa-small { margin: 0; color: var(--text-muted); font-size: 13.5px; }
	.ps-setup .wa-step { display: grid; grid-template-columns: 32px minmax(0, 1fr) auto; gap: 14px; align-items: center;
		padding: 15px 0; border-top: 1px solid var(--border-color); }
	.ps-setup .wa-step:first-child { border-top: 0; }
	.ps-setup .wa-step b { font-size: 16.5px; }
	.ps-setup .wa-step p { margin: 2px 0 0; color: var(--text-muted); font-size: 14.5px; overflow-wrap: anywhere; }
	.ps-setup .wa-mark { width: 30px; height: 30px; border-radius: 50%; display: grid; place-items: center; font-weight: 700;
		font-size: 14px; border: 2px solid var(--border-color); color: var(--text-muted); }
	.ps-setup .wa-mark.done { background: #2F6E4E; border-color: #2F6E4E; color: #fff; }
	.ps-setup .wa-mark.now { border-color: var(--signal-400, #F55D1A); color: var(--text-color); }
	@media (max-width: 760px) {
		.ps-setup .wa-step { grid-template-columns: 32px minmax(0, 1fr); }
		.ps-setup .wa-step > :nth-child(3) { grid-column: 2; justify-self: start; }
	}
	.wa-choices { display: flex; flex-wrap: wrap; gap: 8px; }
	.modal.dlg-model.dlg-side .wa-rail > .dlg-created-sec:first-child { margin-top: 0; padding-top: 0; border-top: 0; }
	.wa-choices label { margin: 0; font-weight: 400; }
	.wa-choices input { position: absolute; opacity: 0; width: 1px; height: 1px; }
	.wa-choices span { display: block; cursor: pointer; border: 1px solid var(--border-color); border-radius: 999px; padding: 8px 15px;
		background: var(--card-bg); font-size: 14.5px; }
	.wa-choices input:checked + span { border-color: var(--text-color); box-shadow: inset 0 0 0 1px var(--text-color); font-weight: 600; }
	.wa-choices input:focus-visible + span { outline: 2px solid var(--text-color); outline-offset: 2px; }
	.wa-choices.wrong span { border-color: var(--red-500, #c0392b); }
	.wa-text { border: 1px solid var(--border-color); border-radius: 12px; padding: 12px 15px; background: var(--card-bg);
		font-size: 14px; line-height: 1.5; }
	.wa-text p { margin: 0 0 7px; }
	.wa-text p:last-child { margin-bottom: 0; }
	.wa-text summary { cursor: pointer; font-weight: 600; }
	.wa-text details[open] summary { margin-bottom: 9px; }
	`;
	const tag = document.createElement("style");
	tag.id = "ps-account-style";
	tag.textContent = css;
	document.head.appendChild(tag);
};

// A Swiss or Liechtenstein IBAN whose control digits are right. The hub checks it again, and says no to a QR-IBAN.
payments.setup.is_iban = function (text) {
	const iban = String(text || "")
		.replace(/\s+/g, "")
		.toUpperCase();
	if (!/^(CH|LI)\d{7}[0-9A-Z]{12}$/.test(iban)) return false;
	const digits = (iban.slice(4) + iban.slice(0, 4)).replace(/[A-Z]/g, (letter) => letter.charCodeAt(0) - 55);
	return [...digits].reduce((rest, digit) => (rest * 10 + Number(digit)) % 97, 0) === 1;
};

payments.setup.WalleeAccount = class {
	constructor(page) {
		this.page = page;
		this.data = null;
		this.asked_at = 0;
		this.looks_left = 0;
		payments.setup.account_style_once();
		// Back from Wallee's page or from another tab: the account may have moved meanwhile.
		window.addEventListener("focus", () => this.look_again());
	}

	call(name, args, words) {
		return frappe
			.call({
				method: `payments.api.wallee_account.${name}`,
				args: args || {},
				freeze: Boolean(words),
				freeze_message: words,
			})
			.then((r) => r.message);
	}

	async open() {
		let data = null;
		try {
			data = await this.call("get_account");
		} catch (e) {
			console.warn("[wallee account]", e); // the page where one pastes one's access never waits for this
		}
		this.show(data || { view: "own" });
	}

	// ---- what the page shows -------------------------------------------------------------------------------------

	show(data) {
		this.data = data;
		this.asked_at = Date.now();
		if (data.view === "own") return this.show_own();
		this.own_shown = false;
		this.page.$body.off("click.setup").html(data.view === "offer" ? this.offer_html() : this.account_html());
		this.listen();
	}

	// The page where one pastes one's own access, and under its head the way to an account Neoservice opens.
	show_own() {
		if (this.own_shown) return;
		this.own_shown = true;
		this.page.$body.off("click.account");
		this.page.start();
		if (!this.data.offer) return;
		const esc = payments.setup.esc;
		$(`<div class="ps-card">
			<h3 class="wa-lead">${esc(__("No account at Wallee yet?"))}</h3>
			<p class="wa-small">${esc(__("Neoffice opens it for you and sets up the rest. You only sign."))}</p>
			<div class="ps-actions"><button class="btn btn-default btn-sm" data-account="apply">${esc(__("Open my payment account"))}</button></div>
		</div>`).insertAfter(this.page.$body.children(".ps-hero"));
		this.listen();
	}

	listen() {
		this.page.$body.off("click.account").on("click.account", "[data-account]", (e) => {
			e.preventDefault();
			const gesture = e.currentTarget.getAttribute("data-account");
			if (gesture === "apply") return this.apply();
			if (gesture === "own") return this.show_own();
			if (gesture === "sign") return this.sign();
			if (gesture === "terminal") return this.ask_terminal();
			if (gesture === "webhook") return this.retry_webhook();
		});
	}

	head_html(words, state, pill) {
		const esc = payments.setup.esc;
		return `<div class="ps-hero"><div><h2>Wallee</h2><p>${esc(words)}</p></div>${payments.setup.pill(state, pill)}</div>`;
	}

	offer_html() {
		const esc = payments.setup.esc;
		const offer = this.data.offer;
		const [rate, large] = offer.rates;
		const other =
			large && large.label !== rate.label ? __("{0} from CHF 250'000 a year by card.", [large.label]) : "";
		const fact = (big, words) => `<div><b>${esc(big)}</b><span>${esc(words)}</span></div>`;
		return `
			${this.head_html(__("Card and TWINT, in the shop and online."), "todo", __("No account yet"))}
			<div class="ps-card">
				<h3 class="wa-lead">${esc(__("Take card and TWINT payments, set up by Neoffice"))}</h3>
				<div class="wa-facts">
					${fact(rate.label, [rate.details || __("per payment"), other].filter(Boolean).join(" · "))}
					${fact(__("1 signature"), __("at Wallee, with an identity document"))}
					${fact(__("0 setting"), __("till, shop and accounting ready on their own"))}
				</div>
				<p class="wa-small">${esc(offer.fees)}</p>
				<div class="ps-actions">
					<button class="btn btn-primary btn-sm" data-account="apply">${esc(__("Open my payment account"))}</button>
					<button class="wa-quiet" data-account="own">${esc(__("I already have a Wallee account"))}</button>
				</div>
			</div>`;
	}

	step_html(mark, title, words, side) {
		const esc = payments.setup.esc;
		const shown = mark === "done" ? "✓" : mark.replace("now ", "");
		const tone = mark === "done" ? "done" : mark.startsWith("now") ? "now" : "";
		return `<div class="wa-step"><span class="wa-mark ${tone}" aria-hidden="true">${esc(shown)}</span>
			<div><b>${esc(title)}</b>${words ? `<p>${words}</p>` : ""}</div><div>${side || ""}</div></div>`;
	}

	note_html(words, tone) {
		return `<div class="${tone === "warn" ? "ps-warn" : "ps-note"}">${payments.setup.esc(words)}</div>`;
	}

	account_html() {
		const account = this.data.account;
		if (account.state === "Closed") {
			return `
				${this.head_html(__("This payment account is closed."), "error", __("Closed"))}
				<div class="ps-card">
					<p style="margin:0">${payments.setup.esc(__("Write to Neoservice to open it again."))}</p>
					<div class="ps-actions"><button class="wa-quiet" data-account="own">${payments.setup.esc(
						__("I already have a Wallee account")
					)}</button></div>
				</div>`;
		}
		return this.data.set_up ? this.ready_html() : this.way_html();
	}

	// On its way: four steps, one of them the merchant's.
	way_html() {
		const esc = payments.setup.esc;
		const account = this.data.account;
		const at = { Requested: 1, "To Sign": 2, "In Review": 3, Ready: 4, Connected: 4 }[account.state] || 1;
		const mark = (n) => (n < at ? "done" : n === at ? `now ${n}` : String(n));
		const side = (n, now) =>
			n < at
				? payments.setup.pill("ok", __("Done"))
				: n === at
				? now || payments.setup.pill("waiting", __("In progress"))
				: payments.setup.pill("todo", __("Next"));
		const head = {
			1: [__("Your account is being opened."), "waiting", __("In progress")],
			2: [__("One step is left on your side."), "waiting", __("To sign")],
			3: [__("Wallee checks your file. Nothing to do on your side."), "waiting", __("Being checked")],
			4: [__("Your account is active: Neoffice is setting itself up."), "waiting", __("Almost ready")],
		}[at];
		const notes = [];
		if (this.data.stale)
			notes.push(this.note_html(__("Neoservice does not answer right now: this is the last state we know.")));
		if (this.data.problem)
			notes.push(
				this.note_html(__("{0} Neoffice tries again every ten minutes.", [this.data.problem]), "warn")
			);
		if (account.waiting_for === "Neoservice")
			notes.push(this.note_html(__("Neoservice is working on a point of your file.")));
		const correct =
			at === 1 && this.data.offer
				? `<button class="btn btn-default btn-sm" data-account="apply">${esc(__("Correct my application"))}</button>`
				: "";
		return `
			${this.head_html(...head)}
			${notes.join("")}
			<div class="ps-card" style="gap:0">
				${this.step_html(
					mark(1),
					__("Application prepared"),
					esc(at === 1 ? __("Your file is being filled at Wallee.") : __("Your file is filled: nothing to copy.")),
					side(1, correct)
				)}
				${this.step_html(
					mark(2),
					__("Review and sign at Wallee"),
					at > 2
						? "" // signed: what to keep at hand is no longer asked
						: esc(
								__("Keep an identity document at hand. The link is also in the e-mail sent to {0}.", [
									account.contact_email || "",
								])
						  ),
					side(
						2,
						`<button class="btn btn-primary btn-sm" data-account="sign">${esc(__("Open my file"))} ↗</button>`
					)
				)}
				${this.step_html(mark(3), __("Check by Wallee"), esc(__("A few days. You get a message at the end.")), side(3))}
				${this.step_html(mark(4), __("Neoffice sets itself up"), esc(__("Nothing to do.")), side(4))}
			</div>
			${this.rate_html()}`;
	}

	rate_html() {
		const account = this.data.account;
		const words = [account.company_name, account.rate, account.fees].filter(Boolean).join(" · ");
		return words ? `<p class="wa-small">${payments.setup.esc(words)}</p>` : "";
	}

	// Set up: the same parts as the page of a pasted access, each with its state, and the terminals.
	ready_html() {
		const esc = payments.setup.esc;
		const setup = this.data.setup || {};
		const rows = this.page.config.rows;
		const parts = (setup.rows || [])
			.filter((row) => rows[row.key])
			.map((row) => {
				const text = rows[row.key].text(row, setup);
				const detail =
					row.key === "account"
						? esc([this.data.account.company_name, this.data.account.rate].filter(Boolean).join(" · "))
						: text.html || esc(text.detail || "");
				const retry =
					row.key === "webhook" && row.state === "error"
						? ` <button class="btn btn-default btn-xs" data-account="webhook">${esc(__("Try again"))}</button>`
						: "";
				return this.step_html(
					row.state === "ok" ? "done" : "!",
					rows[row.key].label,
					detail,
					payments.setup.pill(row.state, text.pill) + retry
				);
			});
		const asked = this.data.account.terminals_requested || 0;
		parts.push(
			this.step_html(
				"+",
				__("Payment terminal"),
				esc(
					asked
						? __("{0} asked for: Neoservice orders it and comes back to you.", [asked])
						: __("To take cards at the counter.")
				),
				`<button class="btn btn-default btn-sm" data-account="terminal">${esc(
					asked ? __("Ask for another one") : __("Ask for a terminal")
				)}</button>`
			)
		);
		const live = setup.mode === "live";
		return `
			${this.head_html(
				live ? __("You can take payments.") : __("Wallee is in test: no real payment."),
				live ? "live" : "test",
				this.page.config.mode_text(live ? "live" : "test")
			)}
			${this.data.stale ? this.note_html(__("Neoservice does not answer right now: this is the last state we know.")) : ""}
			<div class="ps-card" style="gap:0">${parts.join("")}</div>
			${this.rate_html()}
			<div class="ps-actions" style="justify-content:flex-end">
				<a class="btn btn-default btn-sm" href="/app/payment-terminal-wizard">${esc(__("Link a terminal to the till"))}</a>
				<a class="btn btn-primary btn-sm" href="/app/payment-settings">${esc(__("Who takes what"))}</a>
			</div>`;
	}

	// ---- looking again -------------------------------------------------------------------------------------------

	on_screen() {
		return document.visibilityState === "visible" && (frappe.get_route() || [])[0] === "wallee-setup-wizard";
	}

	is_moving() {
		return this.data && this.data.view === "account" && !this.data.set_up && this.data.account.state !== "Closed";
	}

	// Once, when the person comes back to the page; never more often than every ten seconds.
	async look_again() {
		if (this.looking || !this.is_moving() || !this.on_screen() || Date.now() - this.asked_at < 10000) return;
		this.looking = true;
		try {
			const data = await this.call("get_account");
			if (data && !this.own_shown) this.show(data);
		} catch (e) {
			console.warn("[wallee account]", e); // what is on the screen stays; the next look asks again
		} finally {
			this.looking = false;
		}
	}

	// While something is expected within minutes (the account being opened, the signature): fifteen looks, then rest.
	follow() {
		clearTimeout(this.timer);
		this.looks_left = 15;
		const next = () => {
			this.timer = setTimeout(async () => {
				this.looks_left -= 1;
				await this.look_again();
				if (this.looks_left > 0 && this.is_moving()) next();
			}, 20000);
		};
		next();
	}

	// ---- the merchant's gestures ---------------------------------------------------------------------------------

	async sign() {
		// Opened within the click, addressed once the link is there: a browser blocks a tab opened later.
		const tab = window.open("", "_blank");
		let url = null;
		try {
			url = await this.call("signing_link", {}, __("Opening your file at Wallee…"));
		} finally {
			if (!url && tab) tab.close();
		}
		if (!url) return;
		if (tab) {
			tab.opener = null;
			tab.location.replace(url);
		} else {
			frappe.msgprint({
				title: __("Your file at Wallee"),
				message: `<a href="${payments.setup.esc(url)}" target="_blank" rel="noopener">${payments.setup.esc(
					__("Open my file")
				)} ↗</a>`,
			});
		}
		this.follow();
	}

	async retry_webhook() {
		await this.page.call("setup_webhook");
		this.show(await this.call("get_account"));
	}

	ask_terminal() {
		const d = new frappe.ui.Dialog({
			eyebrow: __("Payments"),
			title: __("Ask for a terminal"),
			size: "small",
			fields: [
				{ fieldname: "quantity", fieldtype: "Int", label: __("How many"), default: 1, reqd: 1 },
				{
					fieldname: "note",
					fieldtype: "Small Text",
					label: __("What it is for"),
					description: __("Counter, deliveries, markets… Neoservice picks the right model with you."),
				},
			],
			primary_action_label: __("Send"),
			primary_action: async (values) => {
				d.disable_primary_action();
				try {
					const data = await this.call("ask_terminal", values, __("Sending…"));
					d.hide();
					this.show(data);
					frappe.show_alert({ message: __("Neoservice has your request."), indicator: "green" });
				} catch (e) {
					d.enable_primary_action();
				}
			},
		});
		d.show();
	}

	// The application: what the ERP knows is filled in, the two agreements are never ticked in advance.
	apply() {
		const esc = payments.setup.esc;
		const offer = this.data.offer;
		const known = this.data.prefill || {};
		const text = Object.fromEntries(offer.texts.map((one) => [one.kind, one]));
		const paragraphs = (words) =>
			words
				.split("\n")
				.map((line) => `<p>${esc(line)}</p>`)
				.join("");
		const field = (fieldname, label, more) => ({
			fieldname,
			fieldtype: "Data",
			label,
			default: known[fieldname] || "",
			...more,
		});
		const band_words = { "Under 250000": __("Less than CHF 250'000"), "From 250000": __("CHF 250'000 and more") };
		const d = new frappe.ui.Dialog({
			eyebrow: __("Payments"),
			title: __("Open your account"),
			size: "large",
			placement: "side",
			fields: [
				{ fieldtype: "Section Break", label: __("Your company") },
				field("company_name", __("Company name"), { reqd: 1, length: 100 }),
				field("street", __("Street and number"), { reqd: 1 }),
				field("iban", __("IBAN the payouts go to"), { reqd: 1 }),
				{ fieldtype: "Column Break" },
				field("company_number", __("Company number (UID)"), { placeholder: "CHE-123.456.789" }),
				field("postcode", __("Postcode"), { reqd: 1, length: 10 }),
				field("city", __("City"), { reqd: 1, length: 100 }),
				{ fieldtype: "Section Break", label: __("The person who signs") },
				field("contact_first_name", __("First name"), { reqd: 1, length: 80 }),
				field("contact_email", __("E-mail"), { reqd: 1, options: "Email" }),
				{ fieldtype: "Column Break" },
				field("contact_last_name", __("Last name"), { reqd: 1, length: 80 }),
				field("contact_phone", __("Phone"), { options: "Phone" }),
				{ fieldtype: "Section Break", label: __("Where you take payments") },
				{ fieldname: "sells_in_shop", fieldtype: "Check", label: __("At the counter"), default: known.sells_in_shop },
				{ fieldtype: "Column Break" },
				{ fieldname: "sells_online", fieldtype: "Check", label: __("Online"), default: known.sells_online },
				field("website", __("Website"), { depends_on: "sells_online" }),
				{ fieldtype: "Section Break", label: __("Taken by card in a year") },
				{ fieldname: "bands", fieldtype: "HTML" },
				{ fieldtype: "Section Break", label: __("Your agreement") },
				{ fieldname: "remuneration_text", fieldtype: "HTML" },
				{ fieldname: "remuneration", fieldtype: "Check", label: __("I have read it and I agree") },
				{ fieldname: "data_processing_text", fieldtype: "HTML" },
				{ fieldname: "data_processing", fieldtype: "Check", label: __("I accept this agreement") },
			],
			primary_action_label: __("Send my request"),
			primary_action: (values) => this.send(d, values, text),
			secondary_action_label: __("Cancel"),
			secondary_action: () => d.hide(),
		});
		this.pick_band = known.volume_band || "";
		d.fields_dict.bands.$wrapper.html(
			`<div class="wa-choices" role="radiogroup" aria-label="${esc(__("Taken by card in a year"))}">${offer.rates
				.map(
					(rate) => `<label><input type="radio" name="wa-band" value="${esc(rate.band)}" ${
						rate.band === this.pick_band ? "checked" : ""
					}><span>${esc(band_words[rate.band] || rate.band)} · ${esc(rate.label)}</span></label>`
				)
				.join("")}</div>`
		);
		d.fields_dict.bands.$wrapper.on("change", "input", (e) => {
			this.pick_band = e.target.value;
			d.fields_dict.bands.$wrapper.find(".wa-choices").removeClass("wrong");
			d.refresh_aside && d.refresh_aside();
		});
		d.fields_dict.remuneration_text.$wrapper.html(
			`<div class="wa-text" lang="fr">${paragraphs(text.remuneration.text)}</div>`
		);
		d.fields_dict.data_processing_text.$wrapper.html(
			`<div class="wa-text" lang="fr"><p>${esc(text.data_processing.summary)}</p>
				<details><summary>${esc(__("Read the agreement"))}</summary>${paragraphs(text.data_processing.text)}</details></div>`
		);
		if (d.set_aside) d.set_aside(() => this.rail_html(d, offer));
		// What is no required field and still holds the button back; the theme says it beside the button (save_state.js).
		d.neo_pending = () => {
			const value = (name) => d.fields_dict[name].get_value();
			const open = this.to_correct(d);
			if (!value("sells_in_shop") && !value("sells_online"))
				open.push({ label: __("Where you take payments"), node: d.fields_dict.sells_in_shop.wrapper });
			if (!this.pick_band) open.push({ label: __("Card volume to choose"), node: d.fields_dict.bands.wrapper });
			const unread = ["remuneration", "data_processing"].filter((kind) => !value(kind));
			if (unread.length) open.push({ label: __("Agreements to accept"), node: d.fields_dict[unread[0]].wrapper });
			return open;
		};
		d.show();
	}

	// What is filled in and cannot be right: said in the window, before anything leaves.
	to_correct(d) {
		const typed = (name) => d.fields_dict[name].get_value();
		const wrong = [];
		if (typed("iban") && !payments.setup.is_iban(typed("iban")))
			wrong.push({
				fieldname: "iban",
				label: __("IBAN to correct"),
				message: __("This IBAN does not exist: a character is wrong."),
			});
		if (typed("contact_email") && !frappe.utils.validate_type(typed("contact_email"), "email"))
			wrong.push({
				fieldname: "contact_email",
				label: __("E-mail to correct"),
				message: __("This e-mail address is not complete."),
			});
		return wrong.map((one) => ({ ...one, node: d.fields_dict[one.fieldname].wrapper }));
	}

	// « What will be created », as the form is filled.
	rail_html(d, offer) {
		const esc = payments.setup.esc;
		const values = d.get_values(true) || {};
		const rate = offer.rates.find((one) => one.band === this.pick_band);
		const person = [values.contact_first_name, values.contact_last_name].filter(Boolean).join(" ");
		const line = (title, words) =>
			`<div class="dlg-created-sec is-only"><div class="dlg-created-sec-head"><b>${esc(title)}</b></div>
				<div class="dlg-created-text">${esc(words)}</div></div>`;
		return `<p class="dlg-aside-eyebrow">${esc(__("What will be created"))}</p><div class="dlg-created wa-rail">
			${line(
				values.company_name ? __("The account of {0}", [values.company_name]) : __("Your payment account"),
				__("at Wallee, managed by Neoservice")
			)}
			${line(rate ? rate.label : __("Your rate"), rate ? rate.details || __("per payment") : __("by what you take in a year"))}
			${line(
				person ? __("The access of {0}", [person]) : __("The access of the person who signs"),
				__("by e-mail, to sign and follow the payments")
			)}
			${line(__("Neoffice connected"), __("till, shop, accounting"))}
			<p class="dlg-rail-note">${esc(offer.fees)}</p></div>`;
	}

	async send(d, values, text) {
		const [wrong] = this.to_correct(d);
		if (wrong) {
			d.fields_dict[wrong.fieldname].$input.trigger("focus");
			return frappe.show_alert({ message: wrong.message, indicator: "orange" });
		}
		if (!this.pick_band) {
			d.fields_dict.bands.$wrapper.find(".wa-choices").addClass("wrong").find("input").first().trigger("focus");
			return frappe.show_alert({ message: __("Say how much you take by card in a year."), indicator: "orange" });
		}
		if (!values.sells_in_shop && !values.sells_online)
			return frappe.show_alert({
				message: __("Say where you take payments: in the shop, online, or both."),
				indicator: "orange",
			});
		const missing = ["remuneration", "data_processing"].find((kind) => !values[kind]);
		if (missing) {
			d.fields_dict[missing].$input.trigger("focus");
			return frappe.show_alert({ message: __("Both agreements must be read and accepted."), indicator: "orange" });
		}
		const application = { ...values, volume_band: this.pick_band, country: (this.data.prefill || {}).country || "CH" };
		["remuneration", "data_processing"].forEach((kind) => delete application[kind]);
		d.disable_primary_action();
		try {
			const data = await this.call(
				"open_account",
				{
					application,
					accepted: {
						remuneration: text.remuneration.version,
						data_processing: text.data_processing.version,
					},
				},
				__("Your account is being opened at Wallee. This can take a minute…")
			);
			d.hide();
			this.show(data);
			this.follow();
		} catch (e) {
			d.enable_primary_action(); // the reason is on the screen, what was typed stays
		}
	}
};
