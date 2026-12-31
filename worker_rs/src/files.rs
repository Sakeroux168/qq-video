use crate::*;
use std::io;
use tempfile::TempPath;

fn parts(rel: &str) -> Result<Vec<&str>> {
    let fields: Vec<_> = rel.split(['/', '\\']).collect();
    if fields.iter().any(|s| {
        s.is_empty()
            || s.ends_with(['.', ' '])
            || s.contains([':', '\0', '*', '?', '"', '<', '>', '|'])
            || {
                let device = s.split('.').next().unwrap().trim_end().to_ascii_uppercase();
                matches!(
                    device.as_str(),
                    "CON" | "NUL" | "PRN" | "AUX" | "CONIN$" | "CONOUT$"
                ) || device
                    .strip_prefix("COM")
                    .or_else(|| device.strip_prefix("LPT"))
                    .is_some_and(|n| n.len() == 1 && n.as_bytes()[0].is_ascii_digit())
            }
    }) {
        return Err("invalid relative path".into());
    }
    Ok(fields)
}
pub fn join(root: &Path, rel: &str) -> Result<PathBuf> {
    if !root.is_absolute() || !root.is_dir() {
        return Err("share offline".into());
    }
    let mut p = root.to_path_buf();
    for s in parts(rel)? {
        p.push(s);
        match p.symlink_metadata() {
            Ok(m) => {
                #[cfg(windows)]
                {
                    use std::os::windows::fs::MetadataExt;
                    if m.file_attributes() & 0x400 != 0 {
                        return Err("reparse point".into());
                    }
                }
                if m.is_symlink() {
                    return Err("symlink".into());
                }
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound => (),
            Err(e) => return Err(e.into()),
        }
    }
    Ok(p)
}
fn nas_parts(s: &str) -> Result<Vec<&str>> {
    let tail = s.strip_prefix(r"\\10.1.16.9\").ok_or("invalid unc path")?;
    let v = parts(tail)?;
    if v.len() < 2 || v[0].ends_with('$') {
        return Err("invalid unc share".into());
    }
    Ok(v)
}
pub fn nas(s: &str) -> Result<PathBuf> {
    let v = nas_parts(s)?;
    join(
        &PathBuf::from(r"\\10.1.16.9\").join(v[0]),
        &v[1..].join("\\"),
    )
}
pub fn key(p: &Path) -> String {
    let s = p.to_string_lossy();
    if cfg!(windows) {
        s.replace('/', "\\").to_lowercase()
    } else {
        s.into_owned()
    }
}
pub fn retry<T>(mut f: impl FnMut() -> io::Result<T>) -> io::Result<T> {
    for n in 1..=5 {
        match f() {
            Err(e) if matches!(e.raw_os_error(), Some(5 | 32 | 33)) => {
                thread::sleep(Duration::from_millis(n * 200))
            }
            r => return r,
        }
    }
    f()
}
#[cfg(windows)]
pub fn exclusive(a: &Path, b: &Path) -> io::Result<()> {
    use std::os::windows::ffi::OsStrExt;
    use windows_sys::Win32::Storage::FileSystem::MoveFileExW;
    let wide = |p: &Path| {
        let path = p.to_string_lossy().replace('/', "\\");
        let extended = if !p.is_absolute() || path.starts_with(r"\\?\") {
            path
        } else if let Some(s) = path.strip_prefix(r"\\") {
            format!(r"\\?\UNC\{s}")
        } else {
            format!(r"\\?\{path}")
        };
        std::ffi::OsStr::new(&extended)
            .encode_wide()
            .chain([0])
            .collect::<Vec<_>>()
    };
    let (a, b) = (wide(a), wide(b));
    // Both names are on the destination volume. Never pass REPLACE_EXISTING.
    retry(|| {
        if unsafe { MoveFileExW(a.as_ptr(), b.as_ptr(), 0) } != 0 {
            Ok(())
        } else {
            Err(io::Error::last_os_error())
        }
    })
}
#[cfg(not(windows))]
pub fn exclusive(a: &Path, b: &Path) -> io::Result<()> {
    fs::hard_link(a, b)?;
    fs::remove_file(a)
}
fn numbered(src: &Path, dst: &Path) -> io::Result<PathBuf> {
    let mut path = dst.to_owned();
    for i in 2..=10000 {
        match exclusive(src, &path) {
            Ok(()) => return Ok(path),
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {
                let stem = dst.file_stem().unwrap().to_string_lossy();
                let ext = dst.extension().unwrap_or_default().to_string_lossy();
                path = dst.with_file_name(format!("{stem} ({i}).{ext}"));
            }
            Err(e) => return Err(e),
        }
    }
    Err(io::ErrorKind::AlreadyExists.into())
}
// Copy across drives first, then commit by renaming inside the share.
pub fn stage(local: &Path, dst: &Path) -> Result<TempPath> {
    let dir = dst.parent().ok_or("missing directory")?;
    fs::create_dir_all(dir)?;
    let mut tmp = tempfile::Builder::new()
        .prefix(".qe-")
        .suffix(".part")
        .tempfile_in(dir)?;
    let len = local.metadata()?.len();
    if io::copy(&mut fs::File::open(local)?, tmp.as_file_mut())? != len {
        return Err("short copy".into());
    }
    tmp.as_file().sync_all()?;
    if tmp.as_file().metadata()?.len() != len {
        return Err("incomplete write".into());
    }
    Ok(tmp.into_temp_path())
}
pub fn commit(src: &Path, stage: &Path, out: &Path, backup: &Path) -> Result<(PathBuf, PathBuf)> {
    fs::create_dir_all(backup)?;
    let bak = numbered(
        src,
        &backup.join(src.file_name().ok_or("missing filename")?),
    )?;
    match numbered(stage, out) {
        Ok(dst) => Ok((dst, bak)),
        Err(e) => match numbered(&bak, src) {
            Ok(restored) => {
                Err(format!("commit failed ({e}), restored {}", restored.display()).into())
            }
            Err(r) => Err(format!(
                "commit failed ({e}), rollback failed ({r}), original at {}",
                bak.display()
            )
            .into()),
        },
    }
}
#[test]
fn rollback_and_conflict() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let p = dir.path();
    let src = p.join("中文.mov");
    let out = src.with_extension("mp4");
    let bak = p.join("结尾原片");
    fs::write(&src, b"original")?;
    fs::write(&out, b"other")?;
    assert!(commit(&src, &p.join("missing"), &out, &bak).is_err());
    assert_eq!(fs::read(&src)?, b"original");
    fs::write(bak.join(src.file_name().unwrap()), b"old")?;
    let tmp = stage(&src, &out)?;
    let (new, old) = commit(&src, &tmp, &out, &bak)?;
    assert_eq!(fs::read(&out)?, b"other");
    assert_eq!(new, p.join("中文 (2).mp4"));
    assert_eq!(old, bak.join("中文 (2).mov"));
    assert_eq!(fs::read(old)?, b"original");
    for s in ["../x", r"foo\..\x", r"C:\x", "x:y", "/x", "a. /b"] {
        assert!(join(p, s).is_err())
    }
    Ok(())
}
#[cfg(windows)]
#[test]
fn windows_sharing_violation() -> Result<()> {
    use std::os::windows::fs::OpenOptionsExt;
    let dir = tempfile::tempdir()?;
    let original = dir.path().join("Foo.mov");
    let alias = dir.path().join("foo.MOV");
    assert_eq!(key(&original), key(&alias));
    fs::write(&original, b"locked")?;
    let lock = fs::OpenOptions::new()
        .read(true)
        .share_mode(1)
        .open(&original)?;
    let hold = thread::spawn(move || {
        thread::sleep(Duration::from_millis(300));
        drop(lock)
    });
    let target = dir.path().join("saved.mov");
    exclusive(&alias, &target)?;
    hold.join().unwrap();
    assert_eq!(fs::read(target)?, b"locked");
    Ok(())
}

#[test]
fn nas_allowlist_is_checked_before_io() {
    assert_eq!(
        nas_parts(r"\\10.1.16.9\media\子目录\clip.mov").unwrap(),
        ["media", "子目录", "clip.mov"]
    );
    for invalid in [
        r"\\10.1.16.90\media\x",
        r"\\10.1.16.9\media\..\x",
        r"\\10.1.16.9\C$\x",
        r"\\10.1.16.9\media\x:stream",
    ] {
        assert!(nas_parts(invalid).is_err());
    }
}
