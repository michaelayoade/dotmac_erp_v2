"""Feature manifest for the holdings module: declares the ``holdings_late_credit`` settings domain (R8 G1 follow-up)
so the settings CLI's registry and the kernel's write-path gate know it. No routes, no audit actions of its own."""

from __future__ import annotations

from dotmac_kernel.features import FeatureManifest

from erp_v2.holdings import late_settings

holdings_feature = FeatureManifest(name="erp_holdings", setting_domains=(str(late_settings.DOMAIN),))
