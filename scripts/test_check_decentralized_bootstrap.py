import unittest
from check_decentralized_bootstrap import validate


def config():
    return {"central_authority_required": False, "bootstrap_peers": [
        {"operator": "operator-a", "multiaddr": "/dns4/a.example.org/tcp/4001/p2p/peerA"},
        {"operator": "operator-b", "multiaddr": "/dns4/b.example.org/tcp/4001/p2p/peerB"},
    ]}


class BootstrapGateTests(unittest.TestCase):
    def test_two_operators_pass_configuration_only(self):
        result = validate(config())
        self.assertEqual(result["status"], "configuration_pass")
        self.assertFalse(result["verified_public_reachability"])

    def test_single_bootstrap_fails(self):
        c = config()
        c["bootstrap_peers"].pop()
        with self.assertRaises(ValueError):
            validate(c)

    def test_shared_operator_fails(self):
        c = config()
        c["bootstrap_peers"][1]["operator"] = "operator-a"
        with self.assertRaises(ValueError):
            validate(c)

    def test_missing_identity_fails(self):
        c = config()
        c["bootstrap_peers"][0]["multiaddr"] = "/dns4/a.example.org/tcp/4001"
        with self.assertRaises(ValueError):
            validate(c)

    def test_central_authority_requirement_fails(self):
        c = config()
        c["central_authority_required"] = True
        with self.assertRaises(ValueError):
            validate(c)



    def test_case_variant_operator_is_one_operator(self):
        c = config()
        c["bootstrap_peers"][1]["operator"] = "Operator-A"
        with self.assertRaises(ValueError):
            validate(c)

    def test_undiallable_multiaddr_rejected(self):
        for addr in ("/ip4/999.999.1.1/tcp/4001/p2p/peerA",
                     "/ip4/1.2.3.4/tcp/99999/p2p/peerA",
                     "/dns4//tcp/4001/p2p/peerA",
                     "/dns4/a.example.org/tcp/4001/p2p/peerA ",
                     "/dns4/a.example.org/p2p/peerA",
                     "/ip6/1.2.3.4/tcp/4001/p2p/peerA"):
            c = config()
            c["bootstrap_peers"][0]["multiaddr"] = addr
            with self.assertRaises(ValueError, msg=addr):
                validate(c)

    def test_extra_fields_rejected(self):
        c = config(); c["central_authority"] = "x"
        with self.assertRaises(ValueError):
            validate(c)

if __name__ == "__main__":
    unittest.main()
