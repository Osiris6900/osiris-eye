//! Regression guard: the `angel-desktop` feature must actually gate the
//! GUI/TLS dependency stack. Previously every dependency was unconditional,
//! so `--no-default-features` still built eframe + native-tls even though
//! the stub `main` needs none of them (fail-open feature gate).

fn manifest() -> String {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/Cargo.toml");
    std::fs::read_to_string(path).expect("read Cargo.toml")
}

fn normalized() -> String {
    manifest().chars().filter(|c| !c.is_whitespace()).collect()
}

#[test]
fn gui_and_tls_deps_are_optional_and_feature_gated() {
    let m = normalized();
    for dep in ["eframe", "futures", "serde_json", "tokio", "tokio-tungstenite"] {
        assert!(
            m.contains(&format!("dep:{dep}")),
            "feature angel-desktop must enable dep:{dep}; manifest:\n{}",
            manifest()
        );
    }
    // Each dependency declaration must carry optional = true.
    assert_eq!(
        m.matches("optional=true").count(),
        5,
        "all five desktop deps must be optional; manifest:\n{}",
        manifest()
    );
}

#[test]
fn unsafe_code_is_forbidden_for_this_package() {
    let m = normalized();
    assert!(
        m.contains("[lints.rust]") && m.contains("unsafe_code=\"forbid\""),
        "manifest must forbid unsafe_code; manifest:\n{}",
        manifest()
    );
}

#[test]
fn unused_tokio_signal_feature_is_not_pulled_in() {
    // angel_desktop.rs uses tokio runtime/time only; `signal` widens the
    // native surface for no caller.
    assert!(
        !normalized().contains("\"signal\""),
        "tokio signal feature must not be enabled; manifest:\n{}",
        manifest()
    );
}
