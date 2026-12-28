<!-- //// Neoffice — added file (no upstream equivalent). -->

# Neoffice fork markers

This file completes the `//// Neoffice` markers carried in the source. It lists the
files that **cannot carry a comment** — DocType and Page JSON, PO/POT catalogues,
images, `.template` scaffolds — so that the divergence map stays complete.

The map is read the same way everywhere in the fleet:

```bash
grep -rn "////" .          # every divergence that lives in code
cat NEOFFICE_FORK_MARKERS.md   # everything that could not carry a comment
```

Base of the divergence: **`8eb79109b71ca1420edfd83977f560d4073f4c5c`**, the tip of `frappe/payments@version-15` of 2026-12-25
(5 commits after the tag `v15.0.1`), merged on 2026-12-25; before it: `5e4913f9793b`, 2026-11-17, merged on 2026-12-11.
Our `version-16` holds the same code on top of **`ab836837e5dd2ed41ddf09d9eb9d2155648f0798`**, the tip of
`frappe/payments@version-16` of 2026-12-25 (4 commits after the tag `v16.0.2`), merged the same day.

---

## payments

### The merge of upstream version-16 and version-15 (2026-12-25)

4 commits on version-16, 5 on version-15, and every one of them is about upstream's own CI: which bot opens the release
pull requests of the Frappe marketplace, which branch may send them (version-16 only from now on), and Python 3.11 for
the version-15 tests. The merges themselves leave the folder `payments/` byte for byte as we had it on each branch: no
DocType, no patch, no web method, nothing to migrate and no restart needed.

- **version-16, one conflict**: `marketplace.yml`, which we removed on 2026-12-21 (`3e44b4e`) and upstream changed. It stays
  removed: a push to our branch would ask for a release of this fork in `frappe/marketplace`. The workflow is also
  disabled in the repository, but a setting does not survive a renamed file, so the contract below holds it.
- **version-15, no conflict**: upstream removes `marketplace.yml` there itself, and so do we now.
- **version-16, nine leftovers of upstream's version-15 line removed** in a commit of its own: the merge of 2026-12-21 had
  kept what only that line holds, so our version-16 differed from upstream's for no reason of ours. Now as upstream's
  version-16: `.pre-commit-config.yaml` and `stripe_settings.json` (byte for byte), no `MANIFEST.in`, no unused `pytz` import
  nor second `api_path` in `paypal_settings.py`, one capture of an authorised Razorpay payment instead of two, no error log
  for a Stripe checkout page opened without its parameters, one cache clear in `make_custom_fields`. `stripe_settings.json`
  is the visible one: upstream's version-15 declares `section_break_5`, `header_img`, `column_break_7` and `redirect_url`
  twice, and the form shows them twice. A migrate of Frappe 16 takes the clean definition. Our version-15 keeps upstream's.
- Read and not taken, because upstream has not released it: `version-15-hotfix` and `version-16-hotfix` hold one change of
  the product, the billing cycle of a subscription shown on the Stripe checkout page (`340cae3`, `35b52b8`).

| Contract | Rule | Pattern | Why |
| --- | --- | --- | --- |
| `.github/workflows/*.yml` | absent | `uses:\s*frappe/marketplace/` | merge of 25.12.2026: a push to our fork never asks for a release in upstream's marketplace. |
| `payments/templates/pages/stripe_checkout.py` | absent | `make_payment\|checkout_html` | 28.12.2026: `/stripe_checkout` charges nothing itself, it opens our page. |

### One path for a payment by Stripe (2026-12-28)

`/stripe/pay` (`www/stripe/`) takes every payment by Stripe online; what upstream charged from the browser's token is gone:

- **removed**: `payments/payment_gateways/stripe_integration.py` (subscriptions sold by a payment link: no request ever asked for
  one, and it could no longer end) and `payments/templates/includes/stripe_checkout.js`. A merge that brings them back has a
  « modify / delete » conflict: keep them deleted.
- **rewritten**: `templates/pages/stripe_checkout.py` and `.html` are a door to our page, since the links already sent name them;
  `stripe_settings.py` answers our page (`get_payment_url`) and makes no charge (`create_request` is gone).
- The billing cycle upstream shows on its page has no place in ours, which takes no subscription.

### The merge of upstream version-15 v15.0.1 (2026-12-11)

7 upstream commits, no conflict. Upstream numbers its releases by framework version now: `payments/__init__.py` reads `15.0.1`
(it was `0.0.1`), which is what the LMS dependency range `payments >=0.0.1,<16.0.0` and its release check accept. The
semantic-release workflow moved to a GitHub App token and the CI client skips TLS toward the MariaDB service: neither runs
here (`Generate Semantic Release`, `CI`, `Linter` and `Publish to the marketplace` are disabled in the repository). The two
contracts of 2026-11-13 below still hold (`hooks.py` and `pyproject.toml` were not touched). No DocType, no patch: no
migration, a restart is enough.

### The merge of upstream version-15 (2026-11-13)

14 conflicts, all in gateways no instance of ours uses (M-Pesa, PayPal, Razorpay, Stripe, Braintree, GoCardless) or
in pages we rewrote; every guard of ours kept, upstream's fixes taken beside them (M-Pesa callback tokens, the
Razorpay order created before checkout, `order_id` out of Razorpay's `prefill`). Upstream's history re-import of
March 2026 moved no module our code imports (only `.github/helper/flake8.conf` was deleted). New upstream gateway:
**Paymob** (Egypt), taken as is except a write right asked in `update_paymob_settings` and the reasons the
whitelist check reads. Two upstream changes were **not** taken, each marked in place and held by a contract below:

- `hooks.py`: upstream's version-15 line declares the Web Form class with `extend_doctype_class` (7665c57), a hook
  only frappe v16 reads. On our frappe v15 the payment class of a Web Form would silently stop applying, so we keep
  `override_doctype_class` (PaymentWebForm subclasses WebForm). Take upstream's at v16.
- `pyproject.toml`: upstream pins `setuptools==84.2.1` as a runtime dependency. 84 ships no `pkg_resources`, which
  passlib and razorpay 1.x import at the top of a module (osiris, 13.11.2026), and a runtime pin moves setuptools
  for every app of the bench. Razorpay goes to upstream's `~=2.0.0`, which no longer needs it.

| Contract | Rule | Pattern | Why |
| --- | --- | --- | --- |
| `payments/hooks.py` | present | `^override_doctype_class = \{"Web Form": "payments\.overrides\.payment_webform\.PaymentWebForm"\}` | merge of 13.11.2026: `extend_doctype_class` is read by frappe v16 only; on v15 the Web Form payment class would stop applying. |
| `pyproject.toml` | absent | `^\s*"setuptools==` | merge of 13.11.2026: a runtime setuptools pin moves the whole bench's setuptools, and 84 no longer ships `pkg_resources` (passlib, razorpay 1.x). |

### The one fact that matters at merge time

**No upstream DocType JSON is modified.** Every `.json` that differs from upstream is a
**new file** for a **new DocType** — verified with
`git diff --name-status <base>..HEAD -- '*.json'`, which returns only `A` lines. Upstream's
`stripe_settings.json`, `paypal_settings.json` and friends are untouched, so there is
nothing to reconcile field by field: take upstream's wholesale.

> Note for whoever reads `CHANGES_NEOSERVICE.md`: that file (last updated 2026-05-13) says
> `stripe_settings.json` would gain `terminal_enabled` and `terminal_default_location_id`.
> **That never happened.** Those two settings live in
> `Provider Channel Settings.config_json` instead, which is what ADR-004's junction table
> is for. `CHANGES_NEOSERVICE.md` is stale in several other places too; this file and the
> `////` markers are the current map.

### The one add/add collision (before the 2026-11-13 merge)

Of the ~190 files this fork adds, exactly **one** now also exists upstream:
**`payments/tests/__init__.py`**, created upstream by `6b288b9` (2026-03-25, *"resolve
merge conflicts between version-15 and develop"*) as an **empty** file. Git will raise an
add/add conflict there and nowhere else — take ours, upstream contributes nothing.
Checked by intersecting our added paths with `upstream/version-15`.

Where the conflicts will really be is in the files we **edit**: `razorpay_settings.py`
(51 upstream commits since the base), `paypal_settings.py` (17),
`templates/pages/stripe_checkout.py` (13, rewritten here on 2026-12-28), `stripe_settings.py` (10),
`braintree_settings.py` (9), `paytm_settings.py` (8), `pyproject.toml` (6),
`mpesa_settings.py` (5), then `stripe_checkout.html` (2) and one each for
`stripe_checkout.css`, `hooks.py`, `.gitignore`. Upstream has not touched
`payments/patches.txt`, nor `templates/includes/stripe_checkout.js`, which we removed.

### New DocTypes — the Provider × Channel × Driver ontology (ADR-001, ADR-004)

Upstream fuses PSP credentials, channel configuration and business logic into one
`*_settings` DocType per PSP, which cannot grow a second channel without copying the
credentials. These seven DocTypes replace that pattern; `Payment Intent` is the single
fact table for every transaction whatever the PSP.

| Path | DocType | Purpose |
|---|---|---|
| `payments/payments/doctype/payment_provider/payment_provider.json` | Payment Provider | one record per PSP: `provider_name`, `display_label`, `enabled`, `mode` (test/live), `driver_class`, `credentials_json` (Password) |
| `payments/payments/doctype/payment_channel/payment_channel.json` | Payment Channel | one record per channel: `channel_code` (`web`, `terminal`, `qr_bridge`, `tap_to_pay`…), `display_label`, `icon`, `ui_kind`, `capabilities_json` |
| `payments/payments/doctype/provider_channel_settings/provider_channel_settings.json` | Provider Channel Settings | the junction, named `{provider}-{channel}`: `driver_class`, `webhook_endpoint`, `config_json` (this is where `terminal_default_location_id`, `webhook_secret`, `twint_merchant_uuid` live) |
| `payments/payments/doctype/payment_intent/payment_intent.json` | Payment Intent | the fact table, 34 fields: `status` FSM, `amount`/`currency`, `refunded_amount` (what went back of it, in one or several refunds, 2026-12-26), `provider`/`channel`/`device`, `provider_intent_id`, `reference_doctype`/`reference_name`, next-action payload, `metadata_json`; the fee the provider keeps (`provider_fee_known`, `provider_fee`, `provider_fee_currency`, `provider_fee_read_at`, `provider_fee_reads`: `api/provider_fees.py`, 2026-12-23) |
| `payments/payments/doctype/payment_event/payment_event.json` | Payment Event | the FSM audit trail: `intent`, `from_status`, `to_status`, `event_source`, `payload_excerpt` |
| `payments/payments/doctype/payment_device/payment_device.json` | Payment Device | a physical reader: `provider_device_id`, `device_type`, `serial_number`, `status`, `last_seen_at`. Upstream has no notion of hardware at all |
| `payments/payments/doctype/webhook_event_log/webhook_event_log.json` | Webhook Event Log | webhook de-duplication and forensics: `event_id` (the natural key), `signature_valid`, `raw_payload`, `received_at`/`processed_at`; `retries`/`alerted_at`, the count and the report of the Stripe sweep (`webhook_common.retry_unfinished_events`, maintenance#2296 audit Q11) |
| `payments/payments/doctype/customer_payment_link/customer_payment_link.json` | Customer Payment Link | ties an ERPNext Customer to its PSP-side customer id, so a returning shopper is recognised |
| `payments/payments/doctype/payment_fee_rate/payment_fee_rate.json` | Payment Fee Rate | what the provider of a mode of payment keeps, by company, as the merchant's contract says: used to estimate the fee of a payment whose provider does not tell it (2026-12-23). Nothing is booked from it |
| `payments/payments/doctype/kept_card/kept_card.json` | Kept Card | a card a customer agreed to have kept, charged later once for at most the amount she accepted: the provider's references, brand, four digits, expiry, the text with its version and date; `Payment Intent.kept_card` names it (2026-12-28) |

All founded by `e32ecf5`, but the last (2026-05-13, *"Phase 1 — unified payment driver layer
(Provider × Channel × Driver)"*).

### New DocTypes — apps we retired and folded into this one

| Path | DocType | Origin |
|---|---|---|
| `payments/payments/doctype/wallee_settings/wallee_settings.json` | Wallee Settings (36 fields) | from the retired `wallee_integration` app — `99e929c` (2026-05-19, ADR-005) |
| `payments/payments/doctype/wallee_location/wallee_location.json` | Wallee Location | idem, `99e929c` |
| `payments/payments/doctype/wallee_terminal_configuration/wallee_terminal_configuration.json` | Wallee Terminal Configuration | idem, `99e929c` |
| `payments/payment_gateways/doctype/twint_bridge_settings/twint_bridge_settings.json` | Twint Bridge Settings | from the retired `twint_integration` app. Renamed from `Twint Settings` by `cc503b1` (2026-05-13); later grew the P12 upload and its expiry fields (`cf61f54`, 2026-06-21) |

Data already on the fleet is migrated by `payments/patches/v15_03/merge_wallee_integration.py`
and `payments/patches/v15_04/merge_twint_integration.py`.

### New DocType — mobile

| Path | DocType | Purpose |
|---|---|---|
| `payments/payments/doctype/mobile_payment_settings/mobile_payment_settings.json` | Mobile Payment Settings (Single) | one place to choose how the phone collects on site: `enable_tap_to_pay` + `tap_to_pay_provider` + `stripe_location`, `enable_twint` + `twint_provider`. `d06eb26` (2026-09-03) |

### New desk Pages

| Path | Page | Origin |
|---|---|---|
| `payments/payments/page/payment_terminal_wizard/payment_terminal_wizard.json` | `payment-terminal-wizard` — *Payment Terminal Wizard*, roles System Manager / Accounts Manager | `99e929c` (2026-05-19), with the Wallee fold-in |
| `payments/payments/page/payrexx_setup_wizard/payrexx_setup_wizard.json` | `payrexx-setup-wizard` — *Payrexx Setup*, same roles | `754ddf4` (2026-09-01) — standing a Payrexx account up by hand means touching six doctypes in the right order |

### Scaffolds — `.template` (data to the checker, Python to a human)

| Path | Origin |
|---|---|
| `payments/drivers/template/provider.py.template` | `7cfe7fa` (2026-05-13, *"Phase 7 runbooks + Phase 8 PSP template"*) — the `PaymentProviderBase` skeleton a new PSP is copied from; see `docs/adding-a-new-psp.md` |
| `payments/drivers/template/channel_driver.py.template` | idem — the `PaymentDriverBase` skeleton, one per (provider, channel) couple |

Deliberately left without a `////` header: they are copied verbatim to seed a new
driver, and the header would be copied with them.

### Empty `__init__.py` — deliberately unmarked

**26** of the added files are empty `__init__.py` package markers (0 bytes), required by
Python and by Frappe's module loader and carrying no content of their own:

`payments/setup/`, `payments/integrations/` (+ `payrexx/`, `twint/`),
`payments/patches/` (+ `v15_03` … `v15_08`),
`payments/payments/doctype/` × 12 (customer_payment_link, mobile_payment_settings,
payment_channel, payment_device, payment_event, payment_intent, payment_provider,
provider_channel_settings, wallee_location, wallee_settings,
wallee_terminal_configuration, webhook_event_log),
`payments/payments/page/` × 2, `payments/payment_gateways/doctype/twint_bridge_settings/`.

They carry no `////` header on purpose: there is nothing to explain, and a header would
be the only content in the file. The package they mark is itself marked. Listed here so
their absence from a `grep -rn "////"` is a recorded decision, not an oversight.

### Images — the TWINT overlay

Ported from the retired `twint_integration` app by `ec69d96` (2026-05-19, *"Phase 11
fusion twint_integration → payments"*). Upstream ships no image of any kind.

Binary (listed here; the eight sibling `.svg` files carry their own `<!-- //// -->` header):

- `payments/public/images/twint/line.png`
- `payments/public/images/twint/twint-app-icon.png`

`loading-spinner.svg` shipped with the same port and was deleted on 2026-09-04: nothing
ever referenced it. The overlay draws its wait spinner from the CSS rule
`.loading-spinner` in `public/css/twint_dialog.css`, on a `<div>` built by
`public/js/twint_dialog.js` — no image is loaded.

### Translations

Upstream `frappe/payments` ships no catalogue at all. Ours is **PO only** — never
`translations/*.csv`, which Frappe loads *after* `locale/*.po` so a fix made only in the
CSV is silently ignored.

- `payments/locale/main.pot` — extracted template, `cc503b1` then regenerated
- `payments/locale/fr.po` — French catalogue, 15 commits, the substantive ones being
  `ef68283` (2026-05-28, first pass), `b6dbd32` (2026-06-21, Twint Bridge Settings
  labels), `ffd59ca` (2026-07-06), `8552492` (2026-07-18, `store_uuid` description),
  `f46761f` (2026-08-21, the card receipt), `f213e01` (2026-08-31, the Payrexx return page)

### CI

Not part of the product divergence, listed for completeness — these are ours and have no
upstream counterpart:

- `.github/workflows/tests.yml` — caller for the reusable fleet CI in the public
  `bvisible/neoffice-ci`, `c58f020` (2026-09-03, wave 2)
- `.github/workflows/fork-markers.yml` — the job that writes these very markers on an
  unmarked push, `d9c4ac8` (2026-09-03)

### English msgids instead of French source strings (2026-10-04)

House rule: the source text of a translatable string is English; the French lives in the
catalogue and the French screen is unchanged. JSON and `.po` files cannot carry a comment, so
those edits are recorded here (the code edits are marked in place with `//// Neoffice`).

- `payments/payment_gateways/doctype/twint_bridge_settings/twint_bridge_settings.json` — `setup_guide_html` is the English text again (restored from `40d14a1^`, where a French literal had replaced it); the French reads exactly as before because the matching entry of `payments/locale/fr.po` now carries that same French.
- Left as it is on purpose: `public/js/twint_dialog.js` keeps the French `Redirection vers TWINT`: it is website JS, and a website page only receives the curated list of JS strings of `neoffice_theme` (`WEBSHOP_JS_STRINGS`).

### The TWINT engine's test data (2026-10-19, maintenance#1721)

The instance's own TWINT engine (`payments/twint_engine/`, every `.py` carries its header) is held to the hub's PHP
bridge by tests whose data cannot carry a comment. All ours, none with an upstream counterpart:

- TWINT's own schemas and the answers the official PHP SDK's hermetic tests serve (github.com/Twint-AG/sdk `2.0.0`,
  MIT per its composer.json), copied by `neoffice-devops/scripts/twint_engine_bench/import_sdk_fixtures.py`; their
  origin is in `payments/twint_engine/testing/twint_sdk/README.md`:
  - `payments/twint_engine/testing/twint_sdk/v10/TWINTMerchantService_v10.wsdl`
  - `payments/twint_engine/testing/twint_sdk/v10/stubs.json`
  - `payments/twint_engine/testing/twint_sdk/v10/twint_base_types_v10.xsd`
  - `payments/twint_engine/testing/twint_sdk/v10/twint_common_types_v10.xsd`
  - `payments/twint_engine/testing/twint_sdk/v10/twint_fault_types_v10.xsd`
  - `payments/twint_engine/testing/twint_sdk/v10/twint_header_types_v10.xsd`
  - `payments/twint_engine/testing/twint_sdk/v10/twint_merchant_service_v10.xsd`
  - `payments/twint_engine/testing/twint_sdk/v8_7/TWINTMerchantService_v8.7.wsdl`
  - `payments/twint_engine/testing/twint_sdk/v8_7/stubs.json`
  - `payments/twint_engine/testing/twint_sdk/v8_7/twint_base_types_v8.7.xsd`
  - `payments/twint_engine/testing/twint_sdk/v8_7/twint_common_types_v8.7.xsd`
  - `payments/twint_engine/testing/twint_sdk/v8_7/twint_fault_types_v8.7.xsd`
  - `payments/twint_engine/testing/twint_sdk/v8_7/twint_header_types_v8.7.xsd`
  - `payments/twint_engine/testing/twint_sdk/v8_7/twint_merchant_service_v8.7.xsd`
- What the hub's PHP bridge answered and sent for every case of `testing/cases.py`, recorded by
  `neoffice-devops/scripts/twint_engine_bench/make_vectors.py` and replayed by `tests/test_twint_engine_vectors.py`:
  - `payments/twint_engine/testing/vectors-v10.json`
  - `payments/twint_engine/testing/vectors-v8_7.json`

## Auto-marked (fork-markers workflow)

- `payments/payments/page/payment_settings/payment_settings.json` — new Page doctype record (`payment-settings`, roles System Manager / Accounts Manager) for the « Payment settings » page — who takes what on the shop and at the till, in a few clicks (0704b05 "feat(payments): « Payment settings », who takes what on the shop and at the till, in a few clicks")
- `payments/payments/page/wallee_setup_wizard/wallee_setup_wizard.json` — new Page doctype record (`wallee-setup-wizard`, roles System Manager / Accounts Manager) for the Wallee one-gesture setup page, mirroring the Payrexx wizard (cae6261 "feat(wallee): the same one-gesture setup page as Payrexx, and Wallee-signed webhooks are proven")
- `payments/payments/page/stripe_setup_wizard/stripe_setup_wizard.json` — new Page doctype record (`stripe-setup-wizard`, roles System Manager / Accounts Manager) for the Stripe one-gesture setup — 2026-12-28
