# //// Neoffice — added file (no upstream equivalent). Creates the channel of Stripe's online payment, `stripe_web`, on the
# //// sites installed before it existed; `after_install` serves the others.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""Create the channel ``stripe_web`` on the sites that lack it.

Its specification lives in ``payments.setup.payment_channels``. Creates the channel alone, no provider and no binding: a
merchant takes payments with Stripe once the merchant has connected it. Idempotent.
"""

from payments.setup.payment_channels import provision_payment_channels


def execute() -> None:
	provision_payment_channels(codes=("stripe_web",))
