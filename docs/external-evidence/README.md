# External evidence drop zone

Drop one signed evidence file per issue here, named `<issue>.json`
(schema: `docs/ISSUE_CLOSE_READINESS.md`), with supporting artifacts under
`artifacts/`. Then run:

```bash
python scripts/issue_close_readiness.py
```

The checker validates fail-closed and prepares draft close comments for
human approval (`--prepare-close-comments <dir>`); it never posts or
closes anything. This README is not evidence. Until real files land here,
the honest state is 0/32 open issues close-ready and PAPER-ONLY
(`live_trading_authorized=false`).
