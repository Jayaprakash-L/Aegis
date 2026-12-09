use git2::{Branch, BranchType, Oid, Repository};
use nu_protocol::{IntoSpanned, LabeledError, Span, Spanned, Value, record};
use std::{
    collections::HashMap,
    ffi::OsStr,
    fmt::Write,
    hash::{DefaultHasher, Hash, Hasher},
    ops::BitAnd,
    path::Path,
    sync::{Mutex, MutexGuard, PoisonError},
};

// git status
// https://github.com/git/git/blob/9875c515535860450bafd1a177f64f0a478900fa/Documentation/git-status.txt

// git status borrowed from here and tweaked
// https://github.com/glfmn/glitter/blob/master/lib/git.rs

#[derive(Default)]
pub struct GStat;

/// The repository of the last call, kept open for the next one.
///
/// A plugin process outlives a call, and a prompt asks about the same repository again and again.
/// Opening it afresh every time reads the index and maps the pack files again, which on a large
/// repository costs about as much as the status itself. libgit2 notices by itself when the index,
/// the references, the packs or an ignore file change on disk, so a kept handle still reports the
/// current state. What it reads from the config it keeps for the life of the handle
/// (`core.excludesFile`, `core.ignorecase` and others), so a handle is only reused while the
/// config is the one it was opened with, see [`config_fingerprint`].
///
/// The handle is taken out for the length of a call rather than borrowed, so calls running at the
/// same time never wait on each other: the first gets the kept handle and the others open their
/// own.
///
/// Nothing is kept on Windows. An open handle holds the pack files open, and there that stops
/// `git gc` from deleting the packs it replaced and anyone from moving or removing the repository
/// for as long as the plugin runs.
#[derive(Default)]
pub struct RepoCache(Mutex<Option<KeptRepo>>);

impl RepoCache {
    /// Take the kept repository out if it is the one with this git directory and its config is
    /// unchanged. One that fails either test is of no use to a later call, and is closed.
    fn take(&self, git_dir: &Path) -> Option<KeptRepo> {
        // Bound to a name so that the lock is released before the config is read.
        let kept = self.lock().take();
        kept.filter(|kept| {
            kept.repo.path() == git_dir
                && kept.config.is_some()
                && config_fingerprint(&kept.repo) == kept.config
        })
    }

    /// Keep `repo` for the next call, replacing whichever one was kept before.
    fn put(&self, repo: KeptRepo) {
        if !cfg!(windows) {
            *self.lock() = Some(repo);
        }
    }

    /// Close the kept repository, so that leaving it also lets go of its files.
    fn clear(&self) {
        self.lock().take();
    }

    fn lock(&self) -> MutexGuard<'_, Option<KeptRepo>> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }
}

/// A repository together with what its config was before the handle was used.
struct KeptRepo {
    repo: Repository,
    /// The [`config_fingerprint`] to compare against on the next call. Taking it before the first
    /// use means that a config changed in the middle of a call fails the comparison too.
    config: Option<u64>,
}

impl KeptRepo {
    /// Open the repository whose git directory is `git_dir`.
    fn open(git_dir: &Path) -> Option<Self> {
        let repo = Repository::open(git_dir).ok()?;
        let config = config_fingerprint(&repo);
        Some(Self { repo, config })
    }
}

/// A hash of every entry in the config `repo` reads, or `None` when it cannot be read.
///
/// Reading the entries makes libgit2 check the config files for changes, the ones pulled in with
/// `include.path` as well, so this follows the config on disk even through a handle that is kept
/// open. The values libgit2 has already acted on do not follow, which is why a different
/// fingerprint means opening the repository again. Two inputs that no config file records go in
/// too: the branch HEAD points at, for `onbranch` includes, and whether the 