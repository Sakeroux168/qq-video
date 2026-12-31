#![cfg_attr(windows, windows_subsystem = "windows")]
mod deploy;
mod encode;
mod files;
mod hub;
mod media;
#[cfg(test)]
mod mock;
use serde_json::{json, Value};
use sha1::{Digest, Sha1};
use std::{
    env, fs,
    path::{Path, PathBuf},
    sync::Arc,
    thread,
    time::Duration,
};
type Result<T> = std::result::Result<T, Box<dyn std::error::Error + Send + Sync>>;
fn s<'a>(t: &'a Value, k: &str) -> &'a str {
    t[k].as_str().unwrap_or("").trim()
}
fn num(t: &Value, k: &str, d: f64) -> f64 {
    t[k].as_f64()
        .or_else(|| s(t, k).parse().ok())
        .filter(|v| v.is_finite())
        .unwrap_or(d)
}
fn int(t: &Value, k: &str, d: u32, min: u32, max: u32) -> u32 {
    let n = num(t, k, d as f64);
    if n == 0. {
        d
    } else {
        n.clamp(min as f64, max as f64) as u32
    }
}
fn read(p: &Path) -> Result<Value> {
    Ok(serde_json::from_str(
        fs::read_to_string(p)?.trim_start_matches('\u{feff}'),
    )?)
}
fn identity(cfg: &Value, host: &str, dir: &Path, prod: bool) -> String {
    let id = s(cfg, "worker_id");
    let id = if id.is_empty() {
        let path = dir.to_string_lossy();
        let path = path
            .strip_prefix(r"\\?\")
            .unwrap_or(&path)
            .replace(r"UNC\", r"\\")
            .to_lowercase();
        let hash = format!("{:x}", Sha1::digest(format!("{host}|{path}")));
        format!("w_{host}_{}", &hash[..8])
    } else {
        id.into()
    };
    if prod {
        id
    } else {
        format!("rs_test_{id}")
    }
}
fn resolve(cfg: &Value, prod: bool) -> PathBuf {
    let root = PathBuf::from(s(cfg, "share_root"));
    if !prod || root.is_dir() {
        return root;
    }
    #[cfg(windows)]
    if root.is_absolute() {
        let rest = root.components().skip(2).collect::<PathBuf>();
        if !rest.as_os_str().is_empty() {
            for d in (b'D'..=b'Z').rev() {
                let p = PathBuf::from(format!("{}:\\", d as char)).join(&rest);
                if p.is_dir() {
                    return p;
                }
            }
        }
    }
    let unc = PathBuf::from(s(cfg, "share_unc"));
    if unc.is_dir() {
        unc
    } else {
        root
    }
}
fn ffmpeg(cfg: &Value, dir: &Path) -> PathBuf {
    let bin = if cfg!(windows) {
        "ffmpeg.exe"
    } else {
        "ffmpeg"
    };
    [
        PathBuf::from(s(cfg, "ffmpeg")),
        env::var_os("FFMPEG_PATH")
            .map(PathBuf::from)
            .unwrap_or_default(),
        dir.join(bin),
        dir.join("_internal").join(bin),
    ]
    .into_iter()
    .chain(env::split_paths(&env::var_os("PATH").unwrap_or_default()).map(|p| p.join(bin)))
    .find(|p| p.is_file())
    .unwrap_or_default()
}
#[derive(Clone)]
struct Context {
    root: PathBuf,
    ff: PathBuf,
    nv: bool,
    prod: bool,
}
fn heavy(kind: &str) -> bool {
    matches!(
        kind,
        "vertical"
            | "custom_transcode"
            | "outro_cut"
            | "slim_vertical"
            | "blur_video"
            | "cut_video"
    )
}
impl Context {
    fn job(&self, t: &Value) -> Value {
        self.execute(t)
            .unwrap_or_else(|e| json!({"ok":false,"error":e.to_string()}))
    }
    fn execute(&self, t: &Value) -> Result<Value> {
        let kind = s(t, "kind");
        if kind == "uplink_bench" {
            return hub::bench(t, self.prod);
        }
        if !heavy(kind) && !matches!(kind, "audio_check" | "extract_frames") {
            return Err("unsupported task".into());
        }
        let unc = kind == "custom_transcode"
            && (!s(t, "unc_src").is_empty() || !s(t, "unc_out").is_empty());
        let source = if unc {
            if !self.prod || !cfg!(windows) {
                return Err("UNC disabled".into());
            }
            files::nas(s(t, "unc_src"))
        } else {
            files::join(&self.root, s(t, "rel_path"))
        };
        let Some(src) = source.ok().filter(|p| p.is_file()) else {
            return Ok(
                json!({"ok":false,"error_code":"source_missing","error":"source not found"}),
            );
        };
        if !self.ff.is_file() {
            return Ok(
                json!({"ok":false,"error_code":"ffmpeg_missing","error":"missing ffmpeg.exe"}),
            );
        }
        match kind {
            "audio_check" => media::audio(&self.ff, &src, t),
            "extract_frames" => media::frames(&self.ff, &src, t),
            _ => encode::encode(self, t, &src, unc),
        }
    }
}
fn start() -> Result<()> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    let arg = |k: &str| {
        args.windows(2)
            .find(|a| a[0] == k)
            .map(|a| PathBuf::from(&a[1]))
    };
    let flag = |k: &str| args.iter().any(|a| a == k);
    let exe = env::current_exe()?;
    let dir = exe.parent().ok_or("no program directory")?;
    let cwd = env::current_dir()?;
    if let Some(job) = arg("--job") {
        let p = read(&job)?;
        let root = job.canonicalize()?.parent().unwrap().join("media");
        let ctx = Context {
            root,
            ff: ffmpeg(&p, dir),
            nv: false,
            prod: false,
        };
        let result = ctx.job(&p);
        fs::write(
            job.with_extension("result.json"),
            serde_json::to_vec(&result)?,
        )?;
        return Ok(());
    }
    // Legacy Startup links launch the installed image without arguments.
    let prod = !flag("--test") && (flag("--production") || deploy::installed(&exe));
    let config = arg("--config")
        .or_else(|| {
            [dir, &cwd]
                .into_iter()
                .flat_map(|d| {
                    ["config.json", "worker.json", "worker_config.json"].map(|name| d.join(name))
                })
                .find(|p| p.is_file() && prod)
        })
        .ok_or("test mode requires explicit --config")?;
    let mut cfg = read(&config)?;
    if !prod
        && (!hub::loopback(s(&cfg, "master"))
            || config.to_string_lossy().starts_with(r"\\") && cfg!(windows))
    {
        return Err("test mode requires loopback and local scratch media".into());
    }
    if !prod {
        let scratch = config.canonicalize()?.parent().unwrap().join("media");
        if !scratch.is_dir() || scratch.is_symlink() {
            return Err("missing local media directory".into());
        }
        cfg["share_root"] = json!(scratch)
    }
    let host = hostname::get()?.to_string_lossy().into_owned();
    let id = identity(&cfg, &host, dir, prod);
    if s(&cfg, "master").is_empty() || s(&cfg, "token").is_empty() {
        return Err("missing master or token".into());
    }
    let _guard = deploy::instance(prod, cfg["low_priority"] == true)?;
    if prod && deploy::migrate(&cfg, &id, &exe, flag("--install"))? {
        return Ok(());
    }
    let ff = ffmpeg(&cfg, dir);
    let (gpu, nv) = if flag("--cpu") {
        ("CPU".into(), false)
    } else {
        media::gpu(&ff)
    };
    let ctx = Context {
        root: resolve(&cfg, prod),
        ff,
        nv,
        prod,
    };
    let master = hub::Master::new(&cfg, id)?;
    master.serve(cfg, ctx, host, gpu, &exe, &config)
}
fn main() {
    if let Err(e) = start() {
        // Startup failures must be discoverable even with the Windows GUI subsystem.
        // Never record the request, configuration, token or environment.
        if !env::args_os().any(|a| a == "--job") {
            if let Ok(p) = env::current_exe() {
                use std::io::Write;
                if let Ok(mut log) = fs::OpenOptions::new()
                    .create(true)
                    .append(true)
                    .open(p.with_file_name("worker_rs.log"))
                {
                    let reason = e.to_string();
                    let message = if reason.contains("://") || reason.contains("token=") {
                        "connection failed"
                    } else {
                        &reason
                    };
                    let _ = writeln!(log, "{:?} {message}", std::time::SystemTime::now());
                }
            }
        }
        eprintln!("{e}");
        std::process::exit(1);
    }
}
#[test]
fn errors_and_sandbox() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let ctx = Context {
        root: tmp.path().into(),
        ff: PathBuf::new(),
        nv: false,
        prod: false,
    };
    let kinds = [
        "vertical",
        "custom_transcode",
        "outro_cut",
        "audio_check",
        "extract_frames",
        "slim_vertical",
        "blur_video",
        "cut_video",
    ];
    for k in kinds {
        let t = json!({"kind":k,"rel_path":k});
        assert_eq!(ctx.job(&t)["error_code"], "source_missing");
        fs::write(tmp.path().join(k), b"dummy")?;
        assert_eq!(ctx.job(&t)["error_code"], "ffmpeg_missing");
    }
    assert_eq!(ctx.job(&json!({"kind":"publish_video"}))["ok"], false);
    assert_eq!(ctx.job(&json!({"kind":"uplink_bench"}))["ok"], false);
    assert_eq!(
        identity(&json!({"worker_id":"old"}), "host", tmp.path(), false),
        "rs_test_old"
    );
    Ok(())
}
