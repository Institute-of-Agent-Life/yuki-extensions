//! A confirmed change of a deployment that is set up already: several files, taken over as one. Before the first
//! of them is touched the originals are backed up, and everything new is written down under `.yuki/`, whole. A
//! setup that is stopped before that has changed nothing; one that is stopped later is finished by the next.
use super::{add, desktop::hex, desktop::uuid4, owner, replace, settle, taken};
use crate::Error;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    fs, io,
    path::{Path, PathBuf},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

const PRIVATE: &str = ".yuki";
const BACKUPS: &str = ".yuki/backups";
const JOURNAL: &str = ".yuki/setup-change";
const PLAN: &str = "change.json";
/// How a directory in `.yuki` is called until it is whole.
const UNNAMED: &str = ".setup-";
/// As many backups as upstream keeps.
const KEPT: usize = 5;

/// One file of the change.
pub(super) struct File {
    /// Below the deployment directory, or absolute.
    pub(super) name: String,
    /// What was read there, and what the answers and the check were based on.
    pub(super) before: Option<Vec<u8>>,
    pub(super) after: Vec<u8>,
    pub(super) mode: u32,
    /// Whether upstream backs it up.
    pub(super) backed: bool,
}

#[derive(Debug)]
pub(super) enum Trouble {
    /// Somebody else changed a file since it was read. Nothing was written.
    Moved(String),
    Failed(String),
}

impl From<Error> for Trouble {
    fn from(error: Error) -> Self {
        Self::Failed(error.to_string())
    }
}

impl Trouble {
    pub(super) fn error(self) -> Error {
        match self {
            Self::Moved(name) => format!("{name} 刚被另一个程序改动，已保留；请重跑").into(),
            Self::Failed(reason) => reason.into(),
        }
    }
}

/// A file of the change as it is written down. The contents stand beside it, under its number.
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Step {
    name: String,
    before: Option<String>,
    after: String,
    mode: u32,
}

fn digest(content: &[u8]) -> String {
    hex(&Sha256::digest(content))
}

/// What a file that may be replaced holds, or None where there is none. A new file under one of several names
/// would part it from the others.
pub(super) fn now(root: &Path, name: &str) -> Result<Option<Vec<u8>>, Error> {
    let path = root.join(name);
    let unreadable = |_| format!("{name} 无法读取");
    let found = match fs::symlink_metadata(&path) {
        Ok(found) => found,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(unreadable(error).into()),
    };
    #[cfg(unix)]
    let single = std::os::unix::fs::MetadataExt::nlink(&found) == 1;
    #[cfg(not(unix))]
    let single = true;
    if !found.is_file() || !single {
        return Err(format!(
            "{name} 是链接、还有别的硬链接，或不是普通文件，替换它会和另一个名字分开；未做任何修改。先把它换成单独的文件"
        )
        .into());
    }
    Ok(Some(fs::read(&path).map_err(unreadable)?))
}

/// Refuse a file that a link on its way takes out of the deployment, perhaps into another one.
pub(super) fn direct(root: &Path, name: &str) -> Result<(), Error> {
    let path = root.join(name);
    let below = path.strip_prefix(root).ok().and_then(Path::parent);
    let mut place = root.to_path_buf();
    for part in below.into_iter().flat_map(Path::components) {
        place.push(part);
        match fs::symlink_metadata(&place) {
            Ok(found) if found.is_symlink() => {
                return Err(format!(
                    "{name} 所在的目录是链接，写入会落到部署目录之外；未做任何修改。先把它换成真正的目录"
                )
                .into());
            }
            Ok(_) => {}
            Err(_) => break,
        }
    }
    Ok(())
}

/// Make the directories of a deployment that are not there yet, none of them behind a link.
pub(super) fn directories(root: &Path, names: &[&str]) -> Result<(), Error> {
    for name in names {
        direct(root, &format!("{name}/file"))?;
        fs::create_dir_all(root.join(name))
            .map_err(|_| format!("无法建立 {name} 目录，未写入任何配置"))?;
    }
    Ok(())
}

/// The mode a file has, or the one a new file gets.
pub(super) fn mode(path: &Path, new: u32) -> u32 {
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        fs::metadata(path).map_or(new, |found| found.mode() & 0o777)
    }
    #[cfg(not(unix))]
    {
        let _ = path;
        new
    }
}

/// Whether a setup has written here before. Then `finish` looks at what it left.
pub(super) fn used(root: &Path) -> Result<bool, Error> {
    taken(&root.join(PRIVATE))
}

/// Whether a change was confirmed and is not all written.
pub(super) fn left(root: &Path) -> Result<bool, Error> {
    taken(&root.join(JOURNAL))
}

fn make(path: &Path) -> Result<(), Error> {
    let mut builder = fs::DirBuilder::new();
    #[cfg(unix)]
    std::os::unix::fs::DirBuilderExt::mode(&mut builder, 0o700);
    match builder.create(path) {
        Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {
            // What is written here is secret, so not behind a link.
            if fs::symlink_metadata(path)?.is_dir() {
                Ok(())
            } else {
                Err(".yuki 不是普通目录；未做任何修改".into())
            }
        }
        Err(_) => Err("无法建立 .yuki 目录；未做任何修改。请以部署目录的属主运行".into()),
        Ok(()) => Ok(()),
    }
}

/// The private directory, without what an earlier setup had begun there.
fn prepare(root: &Path) -> Result<(), Error> {
    for name in [PRIVATE, BACKUPS] {
        make(&root.join(name))?;
    }
    for item in fs::read_dir(root.join(PRIVATE))? {
        let item = item?;
        let begun = item.file_name().to_string_lossy().starts_with(UNNAMED);
        if begun && item.file_type()?.is_dir() {
            fs::remove_dir_all(item.path())?;
        }
    }
    Ok(())
}

/// A name in `.yuki` that the next setup removes.
fn unnamed(root: &Path) -> Result<PathBuf, Error> {
    Ok(root.join(PRIVATE).join(format!("{UNNAMED}{}", uuid4()?)))
}

/// Upstream's name for a backup: the time in UTC, to the microsecond.
fn stamp(since: Duration) -> String {
    let (days, second) = (since.as_secs() / 86_400, since.as_secs() % 86_400);
    // The civil date, counted in eras of 400 years that begin on the first of March.
    let (era, day) = ((days + 719_468) / 146_097, (days + 719_468) % 146_097);
    let year = (day - day / 1460 + day / 36_524 - day / 146_096) / 365;
    let day = day - (365 * year + year / 4 - year / 100);
    let month = (5 * day + 2) / 153;
    let date = day - (153 * month + 2) / 5 + 1;
    let (year, month) = if month < 10 {
        (era * 400 + year, month + 3)
    } else {
        (era * 400 + year + 1, month - 9)
    };
    format!(
        "{year:04}{month:02}{date:02}T{:02}{:02}{:02}.{:06}Z",
        second / 3600,
        second / 60 % 60,
        second % 60,
        since.subsec_micros()
    )
}

fn stamped(name: &str) -> bool {
    name.len() == 23
        && name.bytes().enumerate().all(|(at, byte)| match at {
            8 => byte == b'T',
            15 => byte == b'.',
            22 => byte == b'Z',
            _ => byte.is_ascii_digit(),
        })
}

/// Copy the originals, for this account alone. The name of the copy, if there was anything to copy.
fn back_up(root: &Path, files: &[File]) -> Result<Option<String>, Error> {
    let originals: Vec<_> = files
        .iter()
        .filter(|file| file.backed)
        .filter_map(|file| Some((&file.name, file.before.as_ref()?)))
        .collect();
    if originals.is_empty() {
        return Ok(None);
    }
    let made = unnamed(root)?;
    make(&made)?;
    for (name, content) in originals {
        add(&made.join(name), content, 0o600, None)?;
    }
    let since = SystemTime::now().duration_since(UNIX_EPOCH)?;
    let name = format!("{BACKUPS}/{}", stamp(since));
    fs::rename(&made, root.join(&name))?;
    settle(&root.join(&name));
    Ok(Some(name))
}

/// Keep the newest backups. One that cannot be removed is tried again by the next setup.
fn prune(root: &Path) {
    let Ok(items) = fs::read_dir(root.join(BACKUPS)) else {
        return;
    };
    let mut backups: Vec<_> = items
        .flatten()
        .filter(|item| item.file_type().is_ok_and(|kind| kind.is_dir()))
        .filter(|item| item.file_name().to_str().is_some_and(stamped))
        .map(|item| item.path())
        .collect();
    backups.sort();
    backups.reverse();
    for old in backups.iter().skip(KEPT) {
        let _ = fs::remove_dir_all(old);
    }
}

/// Write the change down. It counts from the moment its directory has its name.
fn write_down(root: &Path, files: &[File]) -> Result<Vec<Step>, Error> {
    let made = unnamed(root)?;
    make(&made)?;
    let mut steps = Vec::new();
    for file in files {
        if file.before.as_ref() == Some(&file.after) {
            continue;
        }
        add(
            &made.join(steps.len().to_string()),
            &file.after,
            0o600,
            None,
        )?;
        steps.push(Step {
            name: file.name.clone(),
            before: file.before.as_deref().map(digest),
            after: digest(&file.after),
            mode: file.mode,
        });
    }
    add(&made.join(PLAN), &serde_json::to_vec(&steps)?, 0o600, None)?;
    let journal = root.join(JOURNAL);
    fs::rename(&made, &journal)?;
    settle(&journal);
    Ok(steps)
}

/// Bring one file to its new content. False when it holds neither the old one nor the new one.
fn step(root: &Path, number: usize, step: &Step) -> Result<bool, Error> {
    let name = &step.name;
    let path = root.join(name);
    direct(root, name)?;
    let found = now(root, name)?.as_deref().map(digest);
    if found.as_ref() == Some(&step.after) {
        return Ok(true);
    }
    if found != step.before {
        return Ok(false);
    }
    let content = fs::read(root.join(JOURNAL).join(number.to_string()))
        .ok()
        .filter(|content| digest(content) == step.after)
        .ok_or_else(|| format!("{JOURNAL} 里 {name} 的新内容不完整"))?;
    // A new file belongs to whom its directory belongs to.
    let like = path.ancestors().find(|place| place.exists());
    let account = owner(like.unwrap_or(root))?;
    let unchanged =
        || now(root, name).is_ok_and(|found| found.as_deref().map(digest) == step.before);
    let put = |account| replace(&path, &content, step.mode, account, &unchanged);
    put(account)
        .or_else(|error| {
            // Only root can give a new file away; it then belongs to whom writes it.
            if step.before.is_none() && error.kind() == io::ErrorKind::PermissionDenied {
                put(None)
            } else {
                Err(error)
            }
        })
        .map_err(|_| format!("无法写入 {name}；请以它的属主运行").into())
}

/// The change is over: its directory loses its name first, so that a stop leaves nothing half removed.
fn forget(root: &Path) -> Result<(), Error> {
    let done = unnamed(root)?;
    fs::rename(root.join(JOURNAL), &done)?;
    settle(&done);
    let _ = fs::remove_dir_all(done);
    Ok(())
}

/// Give a file its old content back, unless somebody else has changed it since.
fn restore(root: &Path, file: &File) -> Result<(), Error> {
    let found = now(root, &file.name)?;
    if found == file.before || found.as_ref() != Some(&file.after) {
        return Ok(());
    }
    let path = root.join(&file.name);
    match &file.before {
        Some(content) => {
            replace(&path, content, file.mode, owner(&path)?, &|| true)?;
        }
        None => fs::remove_file(&path)?,
    }
    Ok(())
}

/// Write the change, in this order. The name of the backup, if there was anything to back up. When a file
/// cannot be written, those before it get their old content back.
pub(super) fn commit(root: &Path, files: &[File]) -> Result<Option<String>, Trouble> {
    for file in files {
        if now(root, &file.name)? != file.before {
            return Err(Trouble::Moved(file.name.clone()));
        }
    }
    prepare(root)?;
    for file in files {
        direct(root, &file.name)?;
    }
    let backup = back_up(root, files)?;
    let discard = || {
        if let Some(name) = &backup {
            let _ = fs::remove_dir_all(root.join(name));
        }
    };
    let steps = write_down(root, files).inspect_err(|_| discard())?;
    let written = steps.iter().enumerate().try_for_each(|(number, wanted)| {
        if step(root, number, wanted)? {
            return Ok(());
        }
        Err(Error::from(format!(
            "{} 刚被另一个程序改动，已保留",
            wanted.name
        )))
    });
    if let Err(error) = written {
        let missed = files
            .iter()
            .rev()
            .filter(|file| restore(root, file).is_err())
            .count();
        if missed == 0 && forget(root).is_ok() {
            discard();
            return Err(Trouble::Failed(format!("{error}；其他文件已恢复原状")));
        }
        return Err(Trouble::Failed(format!(
            "{error}，已写的文件也没能全部恢复；重跑 yuki setup 会先把这次修改写完"
        )));
    }
    // All of it is written; a journal that stays only makes the next setup look.
    let _ = forget(root);
    prune(root);
    // A first installation has nothing to back up and leaves nothing here.
    for name in [BACKUPS, PRIVATE] {
        let _ = fs::remove_dir(root.join(name));
    }
    Ok(backup)
}

/// Remove the new files that a stopped setup had not given their name yet. They may hold secrets.
fn sweep(path: &Path) {
    let items = path.parent().and_then(|place| fs::read_dir(place).ok());
    for item in items.into_iter().flatten().flatten() {
        let name = item.file_name();
        let begun = name.to_string_lossy().starts_with(".yuki-setup-");
        if begun && item.file_type().is_ok_and(|kind| kind.is_file()) {
            let _ = fs::remove_file(item.path());
        }
    }
}

/// The same in every directory setup writes to, whoever was stopped there. Asked under the lock, so that no
/// other setup is about to name one.
fn tidy(root: &Path) {
    for place in [
        "",
        "data/",
        "data/setup/",
        "webui-config/",
        "webui-config/yuki-core/",
        "config/",
        "character/",
    ] {
        let name = format!("{place}file");
        if direct(root, &name).is_ok() {
            sweep(&root.join(name));
        }
    }
}

/// Finish what a stopped setup had confirmed: the files that somebody has changed since then, which keep
/// their content, or None when nothing was left.
pub(super) fn finish(root: &Path) -> Result<Option<Vec<String>>, Error> {
    tidy(root);
    if !used(root)? {
        return Ok(None);
    }
    prepare(root)?;
    if !left(root)? {
        return Ok(None);
    }
    let journal = root.join(JOURNAL);
    let steps: Vec<Step> = fs::read(journal.join(PLAN))
        .ok()
        .and_then(|plan| serde_json::from_slice(&plan).ok())
        .ok_or_else(|| format!("{JOURNAL} 无法读取；未做任何修改"))?;
    let mut theirs = Vec::new();
    for (number, wanted) in steps.iter().enumerate() {
        if !step(root, number, wanted)? {
            theirs.push(wanted.name.clone());
        }
    }
    for wanted in &steps {
        sweep(&root.join(&wanted.name));
    }
    forget(root)?;
    prune(root);
    Ok(Some(theirs))
}

/// A change as a setup leaves it that is stopped right after it was confirmed.
#[cfg(test)]
pub(super) fn stopped(root: &Path, files: &[File]) {
    prepare(root).unwrap();
    write_down(root, files).unwrap();
}

#[cfg(test)]
mod tests {
    use super::*;

    fn file(name: &str, before: Option<&str>, after: &str) -> File {
        File {
            name: name.into(),
            before: before.map(|text| text.as_bytes().to_vec()),
            after: after.as_bytes().to_vec(),
            mode: 0o600,
            backed: before.is_some(),
        }
    }

    fn deployment() -> tempfile::TempDir {
        let work = tempfile::tempdir().unwrap();
        fs::create_dir(work.path().join("data")).unwrap();
        fs::write(work.path().join("data/models"), "old models").unwrap();
        fs::write(work.path().join(".env"), "KEY=old\n").unwrap();
        work
    }

    fn wanted() -> [File; 3] {
        [
            file("data/setup/pending", None, "chosen"),
            file("data/models", Some("old models"), "new models"),
            file(".env", Some("KEY=old\n"), "KEY=new\n"),
        ]
    }

    fn text(root: &Path, name: &str) -> Option<String> {
        fs::read_to_string(root.join(name)).ok()
    }

    fn held(root: &Path) -> [Option<String>; 3] {
        ["data/setup/pending", "data/models", ".env"].map(|name| text(root, name))
    }

    fn whole(root: &Path) -> bool {
        held(root) == ["chosen", "new models", "KEY=new\n"].map(|text| Some(text.to_owned()))
    }

    #[test]
    fn the_originals_are_backed_up_and_five_backups_stay() {
        let work = deployment();
        let root = work.path();
        let backup = commit(root, &wanted()).unwrap().unwrap();
        assert!(whole(root) && !left(root).unwrap());
        assert_eq!(text(root, &format!("{backup}/.env")).unwrap(), "KEY=old\n");
        assert_eq!(
            text(root, &format!("{backup}/data/models")).unwrap(),
            "old models"
        );
        #[cfg(unix)]
        for name in [&backup, &format!("{backup}/.env")] {
            assert_eq!(mode(&root.join(name), 0) & 0o077, 0);
        }
        // Somebody's own directory there is no backup of this program.
        fs::create_dir(root.join(BACKUPS).join("mine")).unwrap();
        for number in 0..7 {
            let env = text(root, ".env").unwrap();
            commit(
                root,
                &[file(".env", Some(&env), &format!("KEY={number}\n"))],
            )
            .unwrap();
        }
        assert_eq!(fs::read_dir(root.join(BACKUPS)).unwrap().count(), KEPT + 1);
        assert!(!root.join(&backup).exists());
        assert_eq!(fs::read_dir(root.join(PRIVATE)).unwrap().count(), 1);
    }

    #[test]
    fn a_stop_leaves_the_old_state_or_one_that_the_next_run_finishes() {
        let work = deployment();
        let root = work.path();
        let old = held(root);
        // Stopped while it was written down.
        prepare(root).unwrap();
        let begun = unnamed(root).unwrap();
        make(&begun).unwrap();
        fs::write(begun.join("0"), "half").unwrap();
        assert_eq!(finish(root).unwrap(), None);
        assert!(held(root) == old && !begun.exists());
        // Stopped after any number of files.
        for done in 0..=3 {
            let work = deployment();
            let root = work.path();
            prepare(root).unwrap();
            let steps = write_down(root, &wanted()).unwrap();
            for (number, wanted) in steps.iter().take(done).enumerate() {
                assert!(step(root, number, wanted).unwrap());
            }
            let unnamed = root.join(".yuki-setup-abc");
            fs::write(&unnamed, "KEY=new\n").unwrap();
            assert_eq!(finish(root).unwrap(), Some(Vec::new()), "{done}");
            assert!(whole(root) && !left(root).unwrap() && !unnamed.exists());
            assert_eq!(finish(root).unwrap(), None);
        }
    }

    #[test]
    fn what_somebody_else_wrote_stays() {
        let work = deployment();
        let root = work.path();
        fs::write(root.join("data/models"), "theirs").unwrap();
        let refused = commit(root, &wanted()).unwrap_err();
        assert!(matches!(refused, Trouble::Moved(name) if name == "data/models"));
        assert!(!root.join(PRIVATE).exists());
        assert_eq!(text(root, ".env").unwrap(), "KEY=old\n");

        prepare(root).unwrap();
        write_down(root, &wanted()).unwrap();
        assert_eq!(finish(root).unwrap(), Some(vec!["data/models".into()]));
        assert_eq!(text(root, "data/models").unwrap(), "theirs");
        assert_eq!(text(root, ".env").unwrap(), "KEY=new\n");
    }

    #[cfg(unix)]
    #[test]
    fn a_file_that_cannot_be_written_brings_the_others_back() {
        let work = deployment();
        let root = work.path();
        let old = held(root);
        let mut files = Vec::from(wanted());
        // Its directory is a link to nothing.
        std::os::unix::fs::symlink("nowhere", root.join("gone")).unwrap();
        files.push(file("gone/below", None, "never"));
        let failed = commit(root, &files).unwrap_err();
        assert!(matches!(failed, Trouble::Failed(_)));
        assert_eq!(held(root), old);
        assert!(!left(root).unwrap());
        assert_eq!(fs::read_dir(root.join(BACKUPS)).unwrap().count(), 0);
        assert!(!root.join("nowhere").exists());
        // One that is there by the time it is its turn.
        files.pop();
        files.push(file("data/setup/pending", None, "other"));
        assert!(matches!(commit(root, &files), Err(Trouble::Failed(_))));
        assert_eq!(held(root), old);
        assert!(!left(root).unwrap());
    }

    #[cfg(unix)]
    #[test]
    fn a_directory_that_is_a_link_is_not_written_through() {
        let (work, other) = (deployment(), tempfile::tempdir().unwrap());
        let root = work.path();
        fs::rename(root.join("data"), other.path().join("data")).unwrap();
        std::os::unix::fs::symlink(other.path().join("data"), root.join("data")).unwrap();
        fs::write(other.path().join("data/.yuki-setup-theirs"), "").unwrap();
        assert!(matches!(commit(root, &wanted()), Err(Trouble::Failed(_))));
        finish(root).unwrap();
        assert_eq!(text(other.path(), "data/models").unwrap(), "old models");
        assert_eq!(text(root, ".env").unwrap(), "KEY=old\n");
        assert!(!other.path().join("data/setup").exists());
        assert!(other.path().join("data/.yuki-setup-theirs").exists());
    }

    #[test]
    fn a_new_file_without_its_name_is_removed_by_the_next_setup() {
        let work = deployment();
        let root = work.path();
        for name in [".yuki-setup-a", "data/.yuki-setup-b"] {
            fs::write(root.join(name), "KEY=secret\n").unwrap();
        }
        fs::create_dir(root.join(".yuki-setup-check")).unwrap();
        assert_eq!(finish(root).unwrap(), None);
        assert!(!root.join(".yuki-setup-a").exists() && !root.join("data/.yuki-setup-b").exists());
        assert!(root.join(".yuki-setup-check").is_dir() && root.join("data/models").exists());
    }

    #[cfg(unix)]
    #[test]
    fn a_file_with_another_name_is_not_replaced() {
        let work = deployment();
        let root = work.path();
        fs::hard_link(root.join(".env"), root.join("other")).unwrap();
        assert!(matches!(commit(root, &wanted()), Err(Trouble::Failed(_))));
        fs::remove_file(root.join("other")).unwrap();
        fs::rename(root.join(".env"), root.join("other")).unwrap();
        std::os::unix::fs::symlink("other", root.join(".env")).unwrap();
        assert!(matches!(commit(root, &wanted()), Err(Trouble::Failed(_))));
        assert_eq!(text(root, "other").unwrap(), "KEY=old\n");
        assert!(!root.join(PRIVATE).exists());
    }

    #[test]
    fn a_backup_is_named_by_its_time() {
        for (seconds, name) in [
            (0, "19700101T000000.000007Z"),
            (951_782_400, "20000229T000000.000007Z"),
            (1_798_761_599, "20261231T235959.000007Z"),
        ] {
            let since = Duration::new(seconds, 7000);
            assert_eq!(stamp(since), name);
            assert!(stamped(name));
        }
        assert!(!stamped("mine"));
    }
}
