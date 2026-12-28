# //// Neoffice — added file (no upstream equivalent). A declined Stripe card is said on our
# //// payment page and a retry is still possible. Commits: 187b5c8 2026-05-20.
"""Stripe declined card → the reason on our payment page → assert retry possible."""

from __future__ import annotations

import pytest
from playwright.sync_api import expect

from helpers import (
	add_to_cart,
	open_cart,
	proceed_to_checkout,
	complete_information_step,
	complete_shipping_step,
	select_payment_method,
	click_pay,
	pay_on_our_stripe_page,
)


@pytest.mark.edge
@pytest.mark.psp_stripe
def test_stripe_declined_card(logged_in_page, paying_item, base_url):
	page = logged_in_page

	add_to_cart(page, base_url, paying_item["route"])
	open_cart(page, base_url)
	proceed_to_checkout(page, base_url)

	complete_information_step(page)
	complete_shipping_step(page)

	select_payment_method(page, "stripe")
	click_pay(page)
	# Stripe test card that always declines: 4000 0000 0000 0002
	pay_on_our_stripe_page(page, card="4000 0000 0000 0002")

	# The buyer stays on the payment, reads why, and may try another card.
	expect(page.locator("#npay-error")).to_be_visible(timeout=45_000)
	expect(page.locator("#npay-error")).not_to_be_empty()
	expect(page.locator("#npay-submit")).to_be_enabled()
	assert "/stripe/pay" in page.url, f"unexpected URL after decline: {page.url}"
