//! Where one running copy of the desktop keeps downloads awaiting import.
//!
//! Every copy has its own folder and holds a lock beside it. The operating
//! system drops the lock when the copy ends, even after a crash, so the next
//! start removes what ended copies left and never a running copy's downloads.

use std::{
    fs::{self, File, OpenOptions},
    io,
    path::{Path, PathBuf},
};

const LOCK_EXTENSION: &str = "lock";

pub(crate) struct DownloadStaging {
    directory: PathBuf,
    lock: File,
}

impl DownloadStaging {
    pub(crate) fn open(
        root: &Path,
        mut new_name: impl FnMut() -> Result<String, String>,
    ) -> Result<Self, String> {
        fs::create_dir_all(root)
            .and_then(|_| clear_ended(root))
            .map_err(|error| format!("cannot clear stale browser downloads: {error}"))?;
        for _ in 0..8 {
            let directory = root.join(new_name()?);
            let path = lock_path(&directory);
            let lock = claim(&path, true)
                .map_err(|error| format!("cannot prepare browser downloads: {error}"))?;
            // Another starting copy may have taken the new lock for a stale
            // one, and removed it, before it was held.
            let Some(lock) = lock.filter(|_| path.exists()) else {
                continue;
            };
            fs::create_dir_all(&directory)
                .map_err(|error| format!("cannot prepare browser downloads: {error}"))?;
            return Ok(Self { directory, lock });
        }
        Err("cannot reserve a folder for browser downloads".to_string())
    }

    pub(crate) fn directory(&self) -> &Path {
        &self.directory
    }

    pub(crate) fn remove(self) -> io::Result<()> {
        let Self { directory, lock } = self;
        absent_is_ok(fs::remove_dir_all(&directory))?;
        // Windows cannot remove a file that is still open. Elsewhere the lock is
        // held until its file is gone: a starting copy could take it in between.
        #[cfg(windows)]
        drop(lock);
        let removed = absent_is_ok(fs::remove_file(lock_path(&directory)));
        #[cfg(not(windows))]
        drop(lock);
        removed
    }
}

fn lock_path(directory: &Path) -> PathBuf {
    directory.with_extension(LOCK_EXTENSION)
}

fn absent_is_ok(result: io::Result<()>) -> io::Result<()> {
    match result {
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
        result => result,
    }
}

fn clear_ended(root: &Path) -> io::Result<()> {
    for entry in fs::read_dir(root)? {
        let path = entry?.path();
        if path.extension().is_some_and(|value| value == LOCK_EXTENSION) {
            if let Some(lock) = claim(&path, false)? {
                let directory = path.with_extension("");
                DownloadStaging { directory, lock }.remove()?;
            }
        } else if path.is_dir() {
            // A folder is created only after its lock, so one without is stale.
            if !lock_path(&path).exists() {
                absent_is_ok(fs::remove_dir_all(&path))?;
            }
        } else {
            // Releases before per-copy folders staged files directly here.
            absent_is_ok(fs::remove_file(&path))?;
        }
    }
    Ok(())
}

/// Hold `path` until the returned file closes; None while another copy does.
#[cfg(unix)]
fn claim(path: &Path, create: bool) -> io::Result<Option<File>> {
    use std::os::fd::AsRawFd;

    let file = match OpenOptions::new().write(true).create(create).truncate(false).open(path) {
        Err(error) if error.kind() == io::ErrorKind::NotFound && !create => return Ok(None),
        file => file?,
    };
    // SAFETY: the descriptor is open for as long as `file` lives.
    if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } == 0 {
        return Ok(Some(file));
    }
    match io::Error::last_os_error() {
        error if error.kind() == io::ErrorKind::WouldBlock => Ok(None),
        error => Err(error),
    }
}

#[cfg(windows)]
fn claim(path: &Path, create: bool) -> io::Result<Option<File>> {
    use std::os::windows::fs::OpenOptionsExt;

    const ERROR_SHARING_VIOLATION: i32 = 32;
    match OpenOptions::new().write(true).create(create).truncate(false).share_mode(0).open(path) {
        Ok(file) => Ok(Some(file)),
        Err(error) if error.raw_os_error() == Some(ERROR_SHARING_VIOLATION) => Ok(None),
        Err(error) if error.kind() == io::ErrorKind::NotFound && !create => Ok(None),
        Err(error) => Err(error),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_second_copy_keeps_the_first_ones_downloads_and_clears_ended_copies() {
        let root = std::env::temp_dir().join(format!("nebula-staging-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(root.join("unlocked")).unwrap();
        fs::write(root.join("old.part"), b"x").unwrap();
        let mut count = 0;
        let mut open = || {
            count += 1;
            DownloadStaging::open(&root, || Ok(format!("copy-{count}"))).unwrap()
        };

        let first = open();
        let download = first.directory().join("one.part");
        fs::write(&download, b"x").unwrap();
        let second = open();
        assert_ne!(first.directory(), second.directory());
        assert!(download.exists());
        assert!(!root.join("old.part").exists() && !root.join("unlocked").exists());
        second.remove().unwrap();
        assert!(download.exists());

        // The first copy ends without cleaning up.
        drop(first);
        let third = open();
        assert!(!download.exists());
        third.remove().unwrap();
        assert_eq!(fs::read_dir(&root).unwrap().count(), 0);
        fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    fn copies_starting_and_ending_together_keep_their_own_folder_and_lock() {
        let root = std::env::temp_dir().join(format!("nebula-staging-race-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let count = std::sync::atomic::AtomicUsize::new(0);
        let name = || Ok(format!("copy-{}", count.fetch_add(1, std::sync::atomic::Ordering::Relaxed)));
        std::thread::scope(|scope| {
            for _ in 0..8 {
                scope.spawn(|| {
                    for _ in 0..2000 {
                        let copy = DownloadStaging::open(&root, name).unwrap();
                        std::thread::yield_now();
                        assert!(copy.directory().exists() && lock_path(copy.directory()).exists());
                        copy.remove().unwrap();
                    }
                });
            }
        });
        fs::remove_dir_all(&root).unwrap();
    }
}
