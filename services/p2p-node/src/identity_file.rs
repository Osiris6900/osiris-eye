//! Private key file handling shared by the node and relay binaries.
//!
//! A private key must never exist on disk with group/other access, not
//! even between creation and a later `chmod`, and a pre-existing key
//! file with permissive mode is refused rather than silently used.
//! Creation is `create_new` with mode 0600 on Unix, so a pre-planted
//! symlink at the target path fails instead of being followed.

use std::{error::Error, fs::OpenOptions, io::Write, path::Path};

/// Identity protobuf encodings and transport keys are well under this.
const MAX_PRIVATE_KEY_BYTES: u64 = 64 * 1024;

/// Read an existing private key file, refusing group/other-readable
/// files on Unix. The operator remedy is `chmod 600 <path>`.
pub fn read_private_file(path: &Path) -> Result<Vec<u8>, Box<dyn Error>> {
    let metadata = std::fs::metadata(path)?;
    if !metadata.is_file() {
        return Err(format!("private key path {} is not a regular file", path.display()).into());
    }
    if metadata.len() > MAX_PRIVATE_KEY_BYTES {
        return Err(format!("private key file {} is oversized", path.display()).into());
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if metadata.permissions().mode() & 0o077 != 0 {
            return Err(format!(
                "private key file {} must have mode 0600 or stricter (chmod 600)",
                path.display()
            )
            .into());
        }
    }
    Ok(std::fs::read(path)?)
}

/// Create a new private key file with mode 0600 from the first byte.
/// Fails if the path already exists (including as a symlink).
pub fn write_new_private_file(path: &Path, bytes: &[u8]) -> Result<(), Box<dyn Error>> {
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut file = options.open(path)?;
    file.write_all(bytes)?;
    file.sync_all()?;
    #[cfg(unix)]
    {
        // Make the directory entry itself durable so a crash cannot
        // resurrect a missing key and silently mint a new identity.
        let parent = path
            .parent()
            .filter(|parent| !parent.as_os_str().is_empty())
            .unwrap_or_else(|| Path::new("."));
        std::fs::File::open(parent)?.sync_all()?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;
    use std::sync::atomic::{AtomicU64, Ordering};

    static NEXT: AtomicU64 = AtomicU64::new(0);

    fn temp_path(label: &str) -> PathBuf {
        std::env::temp_dir().join(format!(
            "osiris-identity-file-{label}-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ))
    }

    #[test]
    fn created_key_file_is_private_from_the_first_byte() {
        let path = temp_path("create");
        write_new_private_file(&path, b"secret").unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = std::fs::metadata(&path).unwrap().permissions().mode() & 0o777;
            assert_eq!(mode, 0o600);
        }
        assert_eq!(read_private_file(&path).unwrap(), b"secret");
        // A second create must not truncate the existing key.
        assert!(write_new_private_file(&path, b"other").is_err());
        assert_eq!(read_private_file(&path).unwrap(), b"secret");
        let _ = std::fs::remove_file(path);
    }

    #[cfg(unix)]
    #[test]
    fn permissive_existing_key_file_is_refused() {
        use std::os::unix::fs::PermissionsExt;
        let path = temp_path("permissive");
        std::fs::write(&path, b"secret").unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o644)).unwrap();
        let error = read_private_file(&path).unwrap_err().to_string();
        assert!(error.contains("0600"), "{error}");
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600)).unwrap();
        assert_eq!(read_private_file(&path).unwrap(), b"secret");
        let _ = std::fs::remove_file(path);
    }

    #[cfg(unix)]
    #[test]
    fn create_refuses_preplanted_symlink() {
        let target = temp_path("symlink-target");
        let link = temp_path("symlink");
        std::os::unix::fs::symlink(&target, &link).unwrap();
        assert!(write_new_private_file(&link, b"secret").is_err());
        assert!(!target.exists());
        let _ = std::fs::remove_file(link);
    }
}
