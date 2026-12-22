"""Disposable TLS API fixture; never uses production credentials.

Key custody (docs/KEY_CUSTODY.md): the ephemeral TLS key is generated fresh
on every run, never read back from disk, and written 0600 from creation
(temp file + atomic replace, so no broad-permission window). The token
fixture file gets the same treatment.
"""
import base64
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import os
from pathlib import Path
import secrets

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
import uvicorn

def _write_private(path, data):
    """Write ``data`` to ``path`` with mode 0600 from the first byte."""
    temporary = path.with_name(path.name + '.tmp')
    if temporary.is_symlink() or path.is_symlink():
        raise SystemExit('fixture path must not be a symlink')
    descriptor = os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        os.write(descriptor, data)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(temporary, path)


def main():
    root = Path(os.environ['OSIRIS_BROWSER_FIXTURE_DIR'])
    root.mkdir(mode=0o700, exist_ok=True)
    root.chmod(0o700)
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'localhost')])
    now = datetime.now(timezone.utc)
    certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(private.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName('localhost'), x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(private, hashes.SHA256()))
    key_file, ca_file = root / 'key.pem', root / 'ca.pem'
    _write_private(key_file, private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    ca_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    tokens = {role: secrets.token_urlsafe(24) for role in ('viewer', 'analyst', 'operator', 'security_admin')}
    # This isolated browser exercise owns synthetic clock input, just like its
    # synthetic market bars. It does not attest the runtime host's NTP health.
    clock_fixture = {'status': 'healthy', 'reason': 'synchronized',
        'clock_source_id': 'osiris.browser-fixture', 'offset_ms': 0.0,
        'uncertainty_ms': 1.0, 'orders_fail_closed': False,
        'live_trading_authorized': False, 'network_probe': False}
    os.environ['OSIRIS_CLOCK_HEALTH_JSON'] = json.dumps(clock_fixture)
    from osiris_api.control_plane.clock import install_clock_health
    install_clock_health(clock_fixture)
    os.environ.update(OSIRIS_CONTROL_DB=str(root / 'control.sqlite3'), OSIRIS_DB_PATH=str(root / 'research.sqlite3'),
        OSIRIS_PAPER_EXECUTION_DB=str(root / 'paper.sqlite3'), OSIRIS_PAPER_LEDGER_DB=str(root / 'legacy.sqlite3'),
        OSIRIS_CONTROL_MASTER_KEY=base64.b64encode(secrets.token_bytes(32)).decode(),
        OSIRIS_CONTROL_MASTER_KEY_ID='browser-identity-master-1',
        OSIRIS_CONTROL_MASTER_KEY_VERSION='1',
        OSIRIS_ADMIN_TOKENS=json.dumps(tokens),
        OSIRIS_ENV='development', OSIRIS_API_TOKEN='fixture-api-only', OSIRIS_PUBLIC_COINBASE_ENABLED='false',
        OSIRIS_PUBLIC_BINANCE_ENABLED='false', OSIRIS_PUBLIC_STOOQ_ENABLED='false')
    fixture = root / 'fixture.json'
    _write_private(fixture, json.dumps({'tokens': tokens, 'ca': str(ca_file), 'database': str(root / 'worker.sqlite3'),
                                   'execution_database': str(root / 'paper.sqlite3'),
                                   'clock_health_source': 'synthetic-browser-fixture'}).encode())
    # Actual canonical accounting and gateway code, with disposable offline data.
    # No external adapter or real brokerage is enabled by this browser fixture.
    from osiris_api import market_routes
    from osiris_api.control_plane.database import Database
    from osiris_api.control_plane.market_views import MarketViews
    from osiris_api.paper_execution import initialize_paper_account, submit_paper_order, mark_to_market

    class BrowserBars:
        name, mode = 'browser-fixture', 'synthetic'

        def fetch_bars(self, symbol, start, end):
            return [{'symbol': symbol, 'event_time': (datetime.fromisoformat(start) + timedelta(minutes=i)).isoformat(),
                     'available_at': (datetime.fromisoformat(start) + timedelta(minutes=i)).isoformat(),
                     'open': 101, 'high': 102, 'low': 99, 'close': 101, 'volume': 5} for i in range(21)]

    market_routes.market_data_gateway.register_adapter('browser-fixture', BrowserBars(),
        supported_asset_classes=['crypto'], entitlement_reference='offline-browser-fixture-only')
    control_database = Database(str(root / 'control.sqlite3'))
    initialize_paper_account('1000')
    stamp = datetime.now(timezone.utc).isoformat()
    seeded = submit_paper_order(client_order_id='browser-fixture-buy', symbol='BTC-USD', side='BUY',
                               quantity='2', price='100', fee='2', observed_at=stamp, now=stamp)
    if seeded['state'] != 'filled':
        raise RuntimeError('browser_fixture_seed_rejected: ' + seeded['reason'])
    mark_to_market({'BTC-USD': '110'}, observed_at=stamp, now=stamp)
    sources = {'browser-fixture': {'mode': 'synthetic', 'rights_reference': 'offline-browser-fixture-only',
        'expires_at': (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        'kinds': ['options', 'news'], 'entities': ['NIFTY', 'GLOBAL'], 'max_age_seconds': 300}}
    os.environ['OSIRIS_MARKET_VIEW_SOURCES'] = json.dumps(sources)
    views = MarketViews(control_database, sources)
    views.ingest({'id': 'fixture-option-chain', 'source': 'browser-fixture', 'kind': 'options', 'entity': 'NIFTY',
        'event_time': stamp, 'available_at': stamp, 'payload': {
            'underlying': 'NIFTY', 'expiry': (datetime.now(timezone.utc) + timedelta(days=7)).date().isoformat(),
            'currency': 'INR', 'contracts': [{'symbol': 'FIXTURE-NIFTY-CALL', 'option_type': 'CALL', 'strike': '24000',
                'bid': '100', 'ask': '101', 'volume': 10, 'open_interest': 50}]}})
    views.ingest({'id': 'fixture-news', 'source': 'browser-fixture', 'kind': 'news', 'entity': 'GLOBAL',
        'event_time': stamp, 'available_at': stamp, 'payload': {'title': 'Offline fixture research headline',
            'url': 'https://example.invalid/offline-fixture', 'symbols': ['NIFTY'], 'sentiment': None}})
    uvicorn.run('osiris_api.main:app', host='127.0.0.1', port=int(os.getenv('OSIRIS_BROWSER_API_PORT', '18043')), ssl_keyfile=str(key_file), ssl_certfile=str(ca_file), access_log=False)


if __name__ == "__main__":
    main()
