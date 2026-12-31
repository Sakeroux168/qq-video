use crate::*;
use sha2::Sha256;
use std::io::{self, Read};

pub fn hash(p: &Path) -> Result<String> {
    let mut h = Sha256::new();
    io::copy(&mut fs::File::open(p)?, &mut h)?;
    Ok(format!("{:x}", h.finalize()))
}
fn target() -> Result<PathBuf> {
    Ok(
        PathBuf::from(env::var_os("LOCALAPPDATA").ok_or("missing LocalAppData")?)
            .join("pronporm")
            .join("pronporm.exe"),
    )
}
pub fn installed(exe: &Path) -> bool {
    cfg!(windows) && target().is_ok_and(|p| files::key(&p) == files::key(exe))
}
#[cfg(windows)]
pub struct Guard(windows_sys::Win32::Foundation::HANDLE);
#[cfg(windows)]
impl Drop for Guard {
    fn drop(&mut self) {
        unsafe {
            windows_sys::Win32::Foundation::CloseHandle(self.0);
        }
    }
}
#[cfg(windows)]
pub fn instance(prod: bool, low: bool) -> Result<Guard> {
    use windows_sys::Win32::{
        Foundation::{GetLastError, ERROR_ALREADY_EXISTS},
        System::Threading::*,
    };
    let name = if prod {
        r"Local\PP_MediaWorker_Single"
    } else {
        r"Local\QE_RustWorker_Test"
    };
    let name: Vec<_> = name.encode_utf16().chain([0]).collect();
    let wait = env::args_os().any(|a| a == "--handoff");
    for _ in 0..if wait { 150 } else { 1 } {
        let h = unsafe { CreateMutexW(std::ptr::null(), 0, name.as_ptr()) };
        if h.is_null() {
            return Err(io::Error::last_os_error().into());
        }
        let guard = Guard(h);
        if unsafe { GetLastError() } != ERROR_ALREADY_EXISTS {
            if low {
                unsafe {
                    SetPriorityClass(GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS);
                }
            }
            return Ok(guard);
        }
        drop(guard);
        if wait {
            thread::sleep(Duration::from_millis(100))
        }
    }
    Err("another worker is running".into())
}
#[cfg(not(windows))]
pub fn instance(_: bool, _: bool) -> Result<()> {
    Ok(())
}

fn restart(exe: &Path, config: &Path) -> Result<()> {
    media::command(exe)
        .args(["--production", "--handoff", "--config"])
        .arg(config.canonicalize()?)
        .current_dir(exe.parent().unwrap())
        .spawn()?;
    Ok(())
}
#[cfg(windows)]
fn startup(exe: &Path) -> Result<()> {
    let ps = PathBuf::from(env::var_os("SystemRoot").ok_or("missing SystemRoot")?)
        .join(r"System32\WindowsPowerShell\v1.0\powershell.exe");
    let script = r#"$ErrorActionPreference='Stop'
$folder=[Environment]::GetFolderPath('Startup')
$ws=New-Object -ComObject WScript.Shell
$link=$ws.CreateShortcut((Join-Path $folder 'pronporm.lnk'))
$link.TargetPath=$env:QE_WORKER_EXE
$link.Arguments='--production'
$link.Description='QQ Video compute worker'
$link.WorkingDirectory=Split-Path -Parent $env:QE_WORKER_EXE
$link.Save()"#;
    let r = media::run(
        media::command(ps).env("QE_WORKER_EXE", exe).args([
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            script,
        ]),
        20,
    )?;
    if !r.ok {
        return Err("startup shortcut failed".into());
    }
    Ok(())
}
#[cfg(windows)]
pub fn migrate(cfg: &Value, id: &str, exe: &Path, install: bool) -> Result<bool> {
    use std::os::windows::ffi::OsStrExt;
    use windows_sys::Win32::Storage::FileSystem::GetDriveTypeW;
    if cfg["no_migrate"] == true {
        return Ok(false);
    }
    if installed(exe) {
        if install {
            startup(exe)?
        }
        return Ok(false);
    }
    let drive = exe.components().take(2).collect::<PathBuf>();
    let root: Vec<_> = drive.as_os_str().encode_wide().chain([0]).collect();
    let remote =
        exe.to_string_lossy().starts_with(r"\\") || unsafe { GetDriveTypeW(root.as_ptr()) } == 4;
    if !install
        && !remote
        && !exe
            .file_name()
            .is_some_and(|x| x.eq_ignore_ascii_case("minecraft.exe"))
    {
        return Ok(false);
    }
    let dst = target()?;
    let dir = dst.parent().unwrap();
    let config = dir.join("config.json");
    if dst.exists() || config.exists() {
        return Err("existing installation: back up and switch manually".into());
    }
    fs::create_dir_all(dir)?;
    let mut migrated = cfg.clone();
    migrated["worker_id"] = json!(id);
    let mut tmp = tempfile::NamedTempFile::new_in(dir)?;
    serde_json::to_writer_pretty(&mut tmp, &migrated)?;
    tmp.as_file().sync_all()?;
    for bin in ["ffmpeg.exe", "ffprobe.exe"] {
        let src = exe.with_file_name(bin);
        let out = dir.join(bin);
        if src.is_file() && !out.exists() {
            files::exclusive(&files::stage(&src, &out)?, &out)?
        }
    }
    let staged = files::stage(exe, &dst)?;
    if hash(&staged)? != hash(exe)? {
        return Err("migration hash mismatch".into());
    }
    tmp.persist_noclobber(&config)?;
    files::exclusive(&staged, &dst)?;
    startup(&dst)?;
    restart(&dst, &config)?;
    Ok(true)
}
#[cfg(not(windows))]
pub fn migrate(_: &Value, _: &str, _: &Path, _: bool) -> Result<bool> {
    Ok(false)
}

pub fn download(master: &hub::Master, meta: &Value, dir: &Path) -> Result<tempfile::TempPath> {
    let expected = s(meta, "sha256").to_ascii_lowercase();
    let size = meta["size"].as_u64().ok_or("missing size")?;
    if !(1..=512 * 1024 * 1024).contains(&size)
        || expected.len() != 64
        || !expected.bytes().all(|c| c.is_ascii_hexdigit())
    {
        return Err("invalid update metadata".into());
    }
    let response = master.binary()?;
    if response
        .header("Content-Length")
        .and_then(|v| v.parse().ok())
        != Some(size)
        || response
            .header("X-File-SHA256")
            .is_some_and(|v| !v.eq_ignore_ascii_case(&expected))
    {
        return Err("inconsistent update header".into());
    }
    let mut tmp = tempfile::Builder::new()
        .prefix(".qe-update")
        .tempfile_in(dir)?;
    let copied = io::copy(
        &mut response.into_reader().take(size + 1),
        tmp.as_file_mut(),
    )?;
    tmp.as_file().sync_all()?;
    master.status("verifying", "正在校验文件指纹");
    if copied != size || hash(tmp.path())? != expected {
        return Err("update verification failed".into());
    }
    Ok(tmp.into_temp_path())
}
pub fn update(
    master: &hub::Master,
    meta: &Value,
    exe: &Path,
    config: &Path,
    cfg: &Value,
) -> Result<()> {
    if !installed(exe) || cfg["allow_ota"] == false {
        return Err("updates disabled".into());
    }
    let pin = s(cfg, "ota_sha256");
    if !pin.is_empty() && !pin.eq_ignore_ascii_case(s(meta, "sha256")) {
        return Err("not the approved build".into());
    }
    master.status("downloading", "正在下载新版");
    let tmp = download(master, meta, exe.parent().unwrap())?;
    // Keep previous builds for manual rollback, including when upgrading twice.
    let old = exe.with_extension(format!(
        "exe.{}.bak",
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_millis()
    ));
    master.status("restarting", "校验通过，正在重启");
    files::exclusive(exe, &old)?;
    if let Err(e) = files::exclusive(&tmp, exe) {
        files::exclusive(&old, exe)?;
        return Err(e.into());
    }
    if let Err(e) = restart(exe, config) {
        files::exclusive(exe, &tmp)?;
        files::exclusive(&old, exe)?;
        return Err(e);
    }
    Ok(())
}
