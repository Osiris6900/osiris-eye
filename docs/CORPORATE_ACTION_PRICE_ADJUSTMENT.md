# Historical split adjustment

`adjust_historical_print` rewrites a past print onto a later split basis.
It reads stored corporate actions from the instrument master. It does not
fetch a vendor and it does not change a paper position.

## Rule

The exchange print is already on the basis in effect at its event time.
A split is applied only when its effective time is strictly after the print
and at or before the query time. The price is divided by the split ratio.
A 2-for-1 (ratio `2`) halves a pre-split print. Two splits multiply. The
arithmetic has to be exact; `1` divided by `3` is refused.

A print at or after the split keeps the exchange price. A split after the
query time is invisible, so a query cannot see a future action.

Cash dividends are listed under `not_applied_to_price`. They are not
subtracted. `total_return=True` is refused. A symbol change is listed and
does not rename anything. Position splits, dividends and renames belong to
the paper book (open PRs #479 and #486), not to this function.

`paper_position_adjusted`, `vendor_rights_verified` and `live_orders_enabled`
are false. This is process-local arithmetic on stored rows. It is not T08
acceptance and it is not a corporate-action feed from a vendor.

`StreamSymbolNormalizer.replay` calls this function after resolving the
provider symbol at the print's event time. The live stream cursor is a
separate path and stays unadjusted.
