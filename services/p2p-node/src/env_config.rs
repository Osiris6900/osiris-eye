//! Fail-closed operator environment configuration.
//!
//! `env::var(name).ok()` / `.unwrap_or(default)` conflates "not set"
//! with "set to non-Unicode bytes": a configured value the operator
//! actually supplied silently becomes the default (e.g. a relay
//! listen address falling back to binding every interface, or a
//! session secret silently treated as absent). Only `NotPresent`
//! may select a default; a present-but-invalid value is a startup
//! error. Error messages name the variable, never its value.

use std::{env, ffi::OsString, path::PathBuf};

/// Pure core of [`optional_env`], testable without mutating the
/// process environment.
pub fn validate_optional_env(
    name: &str,
    value: Result<String, env::VarError>,
) -> Result<Option<String>, String> {
    match value {
        Ok(value) => Ok(Some(value)),
        Err(env::VarError::NotPresent) => Ok(None),
        Err(env::VarError::NotUnicode(_)) => {
            Err(format!("{name} must contain valid Unicode"))
        }
    }
}

/// `Ok(None)` only when `name` is unset. A set-but-non-Unicode
/// value fails closed instead of silently selecting a default.
pub fn optional_env(name: &str) -> Result<Option<String>, String> {
    validate_optional_env(name, env::var(name))
}

/// Pure core of [`optional_env_path`].
pub fn validate_optional_env_path(
    name: &str,
    value: Option<OsString>,
) -> Result<Option<PathBuf>, String> {
    match value {
        None => Ok(None),
        // A set-but-empty path is a configuration mistake, not a
        // request for the default location (and for opt-in stores
        // it must not count as "configured").
        Some(value) if value.is_empty() => {
            Err(format!("{name} was set but empty"))
        }
        Some(value) => Ok(Some(PathBuf::from(value))),
    }
}

/// Optional filesystem path from the environment. Unset selects
/// the caller's default; set-but-empty fails closed. Non-Unicode
/// paths stay valid (they are legal on Unix).
pub fn optional_env_path(name: &str) -> Result<Option<PathBuf>, String> {
    validate_optional_env_path(name, env::var_os(name))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unset_selects_default_but_non_unicode_fails_closed() {
        assert_eq!(
            validate_optional_env("X", Err(env::VarError::NotPresent)),
            Ok(None)
        );
        assert_eq!(
            validate_optional_env("X", Ok("value".to_string())),
            Ok(Some("value".to_string()))
        );
        let invalid = validate_optional_env(
            "OSIRIS_RELAY_LISTEN_ADDR",
            Err(env::VarError::NotUnicode(OsString::from("secret-bytes"))),
        );
        assert_eq!(
            invalid,
            Err("OSIRIS_RELAY_LISTEN_ADDR must contain valid Unicode".to_string())
        );
        // The configured value must never leak into the error.
        assert!(!invalid.unwrap_err().contains("secret-bytes"));
    }

    #[test]
    fn empty_path_fails_closed_unset_and_set_pass() {
        assert_eq!(validate_optional_env_path("X", None), Ok(None));
        assert_eq!(
            validate_optional_env_path("X", Some(OsString::from(""))),
            Err("X was set but empty".to_string())
        );
        assert_eq!(
            validate_optional_env_path("X", Some(OsString::from("/tmp/key"))),
            Ok(Some(PathBuf::from("/tmp/key")))
        );
    }
}
