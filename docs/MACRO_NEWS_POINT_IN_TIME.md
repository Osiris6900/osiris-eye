# Point-in-time macro and news admission

`admit_point_in_time_record` checks one macro or news record before anything
treats it as a feature input. `scripts/check_macro_news_provenance.py` runs
the same check on a JSON file. Both are offline. Neither fetches a source.

## What is required

The object has exactly these fields: `kind` (`macro` or `news`), `source`,
`subject`, `event_time`, `available_at`, `entitlement_reference`,
`redistribution_rights`, `payload`, `payload_sha256`.

`event_time` is at or before `available_at`, and `available_at` is at or
before the caller-supplied `now`. A later availability is rejected. The
payload digest is SHA-256 of the canonical JSON. A macro payload is a
`series_id` plus a finite `value`, or `value: null` with
`value_status: unavailable`. An unavailable month is not turned into zero.
A news payload is a title and an `https` URL with no userinfo and no fragment.

`redistribution_rights` must be the string `permitted`. A blank entitlement
reference is refused. Adding `synthetic`, `release_evidence`, or
`vendor_rights_verified` changes the shape and is refused.

## What a pass does not mean

The result keeps `vendor_rights_verified`, `t09_accepted`, `t10_accepted`,
`release_evidence` and `live_orders_enabled` false. An operator reference is
not a licence. A file that passes this check is not a genuine vendor or
agency capture unless the operator separately retains that capture and its
digest. BLS monthly capture remains the existing keyless path in
`docs/BLS_MACRO_CAPTURE.md`. This gate does not replace it and does not
promote T10.

## BLOCKED (external/human)

T09 and the genuine-capture half of T10 stay blocked. Unblock T09 with the
original licence evidence in `docs/release/T09_VENDOR_RIGHTS_CHECKLIST.md`.
Unblock the capture half of T10 with a lawful macro or news source, the
retained response bytes, and an independent provenance review. Do not fill
either gap with a synthetic file.
