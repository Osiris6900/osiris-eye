//! Private key file handling shared by the node and relay binaries.
//!
//! A private key must never exist on disk with group/other access, not
//! even between creation and a later `chmod`, and a pre-existing key
//! file with permissive mode is refused rather than silently used.
//! Creation is `create_new` with mode 0600 on Unix, so a pre-planted
//! symlink at the target path fails instead of being followed.

use std::{
    error::Error,
    fs::OpenOptions,
    io::{Read, Write},
    path::Path,
};

/// Identity protobuf encodings and transport keys are well under this.
const MAX_PRIVATE_KEY_BYTES: u64 = 64 * 1024;

/// Read an existing private key file, refusing group/other-readable
/// files on Unix. The operator remedy is `chmod 600 <path>`.
pub fn read_private_file(path: &Path) -> Result<Vec<u8>, Box<dyn Error>> {
    // lstat first and refuse symlinks outright: following one would let
    // a planted link substitute another private file (e.g. the transport
    // key) for the identity key, or point outside the key directory.
    // The opened file is then re-checked against the lstat identity
    // (dev/ino on Unix) so a swap between check and open is detected,
    // and the read itself is bounded rather than trusting the length
    // seen in metadata.
    let link_metadata = std::fs::symlink_metadata(path)?;
    if link_metadata.file_type().is_symlink() || !link_metadata.is_file() {
        return Err(format!("private key path {} is not a regular file", path.display()).into());
    }
    let file = OpenOptions::new().read(true).open(path)?;
    let metadata = file.metadata()?;
    if !metadata.is_file() {
        return Err(format!("private key path {} is not a regular file", path.display()).into());
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::{MetadataExt, PermissionsExt};
        if metadata.dev() != link_metadata.dev() || metadata.ino() != link_metadata.ino() {
            return Err(format!(
                "private key file {} changed while opening; refusing",
                path.display()
            )
            .into());
        }
        if metadata.permissions().mode() & 0o077 != 0 {
            return Err(format!(
                "private key file {} must have mode 0600 or stricter (chmod 600)",
                path.display()
            )
            .into());
        }
    }
    if metadata.len() > MAX_PRIVATE_KEY_BYTES {
        return Err(format!("private key file {} is oversized", path.display()).into());
    }
    let mut bytes = Vec::new();
    file.take(MAX_PRIVATE_KEY_BYTES + 1).read_to_end(&mut bytes)?;
    if bytes.len() as u64 > MAX_PRIVATE_KEY_BYTES {
        return Err(format!("private key file {} is oversized", path.display()).into());
    }
    Ok(bytes)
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
    fn read_refuses_symlink_to_valid_private_key() {
        // A symlink to a well-formed 0600 key must still be refused:
        // following it would substitute whatever file it points at.
        let target = temp_path("read-symlink-target");
        let link = temp_path("read-symlink");
        write_new_private_file(&target, b"secret").unwrap();
        std::os::unix::fs::symlink(&target, &link).unwrap();
        assert!(read_private_file(&link).is_err());
        assert_eq!(read_private_file(&target).unwrap(), b"secret");
        let _ = std::fs::remove_file(link);
        let _ = std::fs::remove_file(target);
    }

    #[test]
    fn read_refuses_oversized_key_file() {
        let path = temp_path("oversized");
        write_new_private_file(&path, &vec![b'x'; 64 * 1024 + 1]).unwrap();
        assert!(read_private_file(&path).is_err());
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
