# //// Neoffice — added file (no upstream equivalent). Creates the shop's TWINT channel `twint_web` on the sites that lack
# //// it. v15_04 made it only where the retired `twint_integration` app was installed and returned before it everywhere
# //// else, already logged as run; `after_install` serves the sites installed since the registry alone. A site in neither
# //// case had seven channels out of eight, and no way to bind TWINT to its shop.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""Create the shop's TWINT channel ``twint_web`` on the sites that lack it.

Its specification lives in ``payments.setup.payment_channels``. Creates the channel alone, no provider and no binding.
Idempotent: a channel that already exists is left exactly as it is.
"""

from payments.setup.payment_channels import provision_payment_channels


def execute() -> None:
	provision_payment_channels(codes=("twint_web",))
