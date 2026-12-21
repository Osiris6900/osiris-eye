//! CLI regression tests over synthetic immutable capture files.
use std::fs;
use std::path::PathBuf;
use std::process::Command;

fn tick(sequence: u32) -> [u8; 28] {
    let mut raw = [0u8; 28];
    raw[..8].copy_from_slice(&1u64.to_le_bytes());
    raw[8..16].copy_from_slice(&100.0f64.to_le_bytes());
    raw[16..24].copy_from_slice(&2.0f64.to_le_bytes());
    raw[24..28].copy_from_slice(&sequence.to_le_bytes());
    raw
}

fn capture(name: &str, sequences: &[u32]) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("osiris-native-feed-test-{}", std::process::id()));
    fs::create_dir_all(&dir).unwrap();
    let path = dir.join(name);
    let bytes: Vec<u8> = sequences.iter().flat_map(|s| tick(*s)).collect();
    fs::write(&path, bytes).unwrap();
    path
}

fn run(files: &[PathBuf]) -> serde_json::Value {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_osiris-native-feed"));
    cmd.arg("--workers").arg("2");
    for file in files {
        cmd.arg("--file").arg(file);
    }
    let output = cmd.output().unwrap();
    assert!(output.status.success(), "stderr: {}", String::from_utf8_lossy(&output.stderr));
    serde_json::from_slice(&output.stdout).unwrap()
}

#[test]
fn same_sequence_via_second_path_is_a_duplicate() {
    // Multipath deduplication (PLATFORM20 W20; scripts/test_native_feed_process.py):
    // one symbol per invocation, so identical sequences arriving via a
    // second capture path are duplicates, not a per-file restart.
    let a = capture("a.bin", &[10, 11, 12]);
    let b = capture("b.bin", &[10, 11, 12]);
    let out = run(&[a, b]);
    assert_eq!(out["processed"], 3);
    assert_eq!(out["duplicates_or_out_of_order"], 3);
    assert_eq!(out["live_execution"], false);
}

#[test]
fn continuing_sequence_in_second_file_is_accepted() {
    let a = capture("c.bin", &[10, 11, 12]);
    let b = capture("d.bin", &[13, 14]);
    let out = run(&[a, b]);
    assert_eq!(out["processed"], 5);
    assert_eq!(out["duplicates_or_out_of_order"], 0);
}

#[test]
fn duplicate_sequence_within_one_file_is_dropped() {
    let a = capture("dup.bin", &[10, 10, 11]);
    let out = run(&[a]);
    assert_eq!(out["processed"], 2);
    assert_eq!(out["duplicates_or_out_of_order"], 1);
}
