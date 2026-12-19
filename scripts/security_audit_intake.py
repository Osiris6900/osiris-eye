"""#380 intake: prints reviewer scope pack summary (no secrets)."""
import os
print("OSIRIS security audit intake — scope pack #529")
print("E2EE:", os.getenv("OSIRIS_E2EE_ENABLED", "0"))
print("live_trading_authorized: False (by design)")
print("Next: attach independent reviewer signoff + fuzz corpus to #380.")
