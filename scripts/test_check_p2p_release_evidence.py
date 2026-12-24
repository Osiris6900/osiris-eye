import hashlib
import unittest
from check_p2p_release_evidence import check, loads

def _d(label, n=64):
    return hashlib.sha256(label.encode()).hexdigest()[:n]

class ReleaseEvidenceTests(unittest.TestCase):
    def record(self):
        return {"commit_sha":_d("commit",40),"clean_checkout":True,"test_passed":True,"duration_seconds":120,"topology":"three_independent_hosts","hosts":[{"host_id":str(i),"binary_sha256":_d("binary")} for i in range(3)],"payload_sha256":_d("payload"),"recipient_digest_matched":True,"nonrecipient_discarded":True,"workflow_url":"https://github.com/Osiris6900/osiris-eye/actions/runs/12345"}
    def test_valid_metadata(self):
        self.assertEqual(check(self.record()), [])
    def test_missing_binary_hash_fails(self):
        r=self.record(); del r["hosts"][0]["binary_sha256"]
        self.assertTrue(check(r))
    def test_same_host_fails(self):
        r=self.record(); r["hosts"][1]["host_id"]="0"
        self.assertTrue(check(r))
    def test_recipient_leak_fails(self):
        r=self.record(); r["nonrecipient_discarded"]=False
        self.assertTrue(check(r))
    def test_short_or_failed_soak_denied(self):
        r=self.record(); r["duration_seconds"]=10; self.assertTrue(check(r))
        r=self.record(); r["test_passed"]=False; self.assertTrue(check(r))
    def test_whitespace_variant_same_host_fails(self):
        r=self.record(); r["hosts"][1]["host_id"]=" 0 "
        self.assertTrue(check(r))
        r=self.record(); r["hosts"][1]["host_id"]="   "
        self.assertTrue(check(r))
    def test_filler_digests_fail(self):
        for field, filler in (("commit_sha", "a"*40), ("payload_sha256", "ab"*32)):
            r=self.record(); r[field]=filler; self.assertTrue(check(r), field)
        r=self.record(); r["hosts"][0]["binary_sha256"]="0"*64
        self.assertTrue(check(r))
    def test_case_variant_hosts_and_bare_url_and_huge_duration_fail(self):
        r=self.record(); r["hosts"][0]["host_id"]="HostA"; r["hosts"][1]["host_id"]="hosta"
        self.assertTrue(check(r))
        for url in ("https://github.com/", "https://github.com/example/repo/actions/runs/1",
                    "https://github.com/Osiris6900/osiris-eye/actions/runs/0"):
            r=self.record(); r["workflow_url"]=url; self.assertTrue(check(r), url)
        r=self.record(); r["duration_seconds"]=10**400; self.assertTrue(check(r))
    def test_duplicate_json_keys_rejected(self):
        with self.assertRaises(ValueError):
            loads('{"test_passed": false, "test_passed": true}')
if __name__=="__main__": unittest.main()
