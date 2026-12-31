use crate::*;
use base64::{engine::general_purpose::STANDARD, Engine};
use regex_lite::Regex;
use std::{
    io::Read,
    process::{Command, Stdio},
    time::Instant,
};

pub fn command(exe: impl AsRef<std::ffi::OsStr>) -> Command {
    #[cfg(windows)]
    use std::os::windows::process::CommandExt;
    let mut c = Command::new(exe);
    #[cfg(windows)]
    c.creation_flags(0x08000000);
    c.stdin(Stdio::null());
    c
}
fn drain(mut pipe: impl Read + Send + 'static, limit: u64) -> thread::JoinHandle<Vec<u8>> {
    thread::spawn(move || {
        let mut v = Vec::new();
        let _ = pipe.by_ref().take(limit).read_to_end(&mut v);
        let _ = std::io::copy(&mut pipe, &mut std::io::sink());
        v
    })
}
pub struct Output {
    pub ok: bool,
    pub data: Vec<u8>,
    pub err: String,
}
pub fn run(cmd: &mut Command, secs: u64) -> Result<Output> {
    let mut child = cmd.stdout(Stdio::piped()).stderr(Stdio::piped()).spawn()?;
    let out = drain(child.stdout.take().unwrap(), 32 << 20);
    let err = drain(child.stderr.take().unwrap(), 1 << 20);
    let start = Instant::now();
    let ok = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status.success(),
            Ok(None) if start.elapsed().as_secs() < secs => {
                thread::sleep(Duration::from_millis(20))
            }
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                return Err("process timeout or wait failure".into());
            }
        }
    };
    Ok(Output {
        ok,
        data: out.join().unwrap_or_default(),
        err: String::from_utf8_lossy(&err.join().unwrap_or_default()).into_owned(),
    })
}
pub fn gpu(ff: &Path) -> (String, bool) {
    let name = run(
        command("nvidia-smi").args(["--query-gpu=name", "--format=csv,noheader"]),
        5,
    )
    .ok()
    .filter(|r| r.ok)
    .map(|r| {
        String::from_utf8_lossy(&r.data)
            .lines()
            .next()
            .unwrap_or("")
            .trim()
            .to_owned()
    })
    .unwrap_or_default();
    let nv=ff.is_file() && run(command(ff).args("-hide_banner -loglevel error -f lavfi -i color=black:s=160x90:d=0.1 -frames:v 1 -c:v h264_nvenc -f null -".split_whitespace()),12).is_ok_and(|r|r.ok);
    let label = if nv { "NVENC" } else { "CPU" };
    (
        if name.is_empty() {
            label.to_owned()
        } else {
            format!("{name} ({label})")
        },
        nv,
    )
}
#[derive(Default, Debug)]
pub struct Info {
    pub w: u32,
    pub h: u32,
    pub dur: f64,
    pub fps: f64,
    pub kbps: u32,
    pub audio: bool,
}
fn re(s: &str) -> Regex {
    Regex::new(s).unwrap()
}
pub fn probe(ff: &Path, p: &Path) -> Result<Info> {
    // Use the same rounded stream values as worker_node, including on FFmpeg-only hosts.
    let txt = run(command(ff).args(["-hide_banner", "-i"]).arg(p), 20)?.err;
    let video = txt
        .lines()
        .find(|l| l.contains("Stream #") && l.contains("Video:"))
        .ok_or("no video stream")?;
    let dims = re(r",\s*(\d{2,5})x(\d{2,5})")
        .captures(video)
        .ok_or("no dimensions")?;
    let (mut w, mut h) = (dims[1].parse()?, dims[2].parse()?);
    if let Some(a) = re(r"(?:rotate\s*:|rotation of)\s*(-?[\d.]+)").captures(&txt) {
        if a[1].parse::<f64>()?.abs().round() as i32 % 180 == 90 {
            std::mem::swap(&mut w, &mut h)
        }
    }
    let mut dur = 0.;
    if let Some(c) = re(r"Duration:\s*(\d+):(\d+):([\d.]+)").captures(&txt) {
        dur = c[1].parse::<f64>()? * 3600. + c[2].parse::<f64>()? * 60. + c[3].parse::<f64>()?;
    }
    let fps = re(r"([\d.]+)\s*(?:fps|tbr)")
        .captures(video)
        .and_then(|c| c[1].parse().ok())
        .unwrap_or(0.);
    let kbps = re(r"(\d+)\s*kb/s")
        .captures(video)
        .or_else(|| re(r"bitrate:\s*(\d+)\s*kb/s").captures(&txt))
        .and_then(|c| c[1].parse().ok())
        .unwrap_or(if dur > 0.5 {
            (p.metadata()?.len() as f64 * 0.008 / dur) as u32
        } else {
            0
        });
    Ok(Info {
        w,
        h,
        dur,
        fps,
        kbps,
        audio: txt
            .lines()
            .any(|l| l.contains("Stream #") && l.contains("Audio:")),
    })
}
pub fn audio(ff: &Path, src: &Path, t: &Value) -> Result<Value> {
    let none = json!({"ok":true,"res":{"hits":[{"kind":"none"}]}});
    let mut dur = num(t, "dur", 0.);
    if t["has_audio"] == false {
        return Ok(none);
    }
    if t["has_audio"].is_null() && dur <= 0. {
        let info = probe(ff, src)?;
        if !info.audio {
            return Ok(none);
        }
        dur = info.dur;
    }
    let mut windows = vec![];
    if dur <= 24. {
        windows.push((0., 24))
    } else {
        for f in [0.5, 0.15, 0.8] {
            let s = (dur * f).min(dur - 8.);
            if windows
                .iter()
                .all(|&(a, _): &(f64, i32)| (s - a).abs() >= 1.)
            {
                windows.push((s, 8))
            }
        }
    }
    let volume = re(r"max_volume:\s*(-?[\d.]+|-inf)\s*dB");
    let mut best: Option<f64> = None;
    for (s, d) in windows {
        let txt = run(
            command(ff)
                .args([
                    "-hide_banner",
                    "-nostats",
                    "-ss",
                    &format!("{s:.2}"),
                    "-t",
                    &d.to_string(),
                    "-i",
                ])
                .arg(src)
                .args(["-vn", "-af", "volumedetect", "-f", "null", "-"]),
            40,
        )?
        .err;
        if let Some(c) = volume.captures(&txt) {
            let db = c[1].parse::<f64>()?;
            if db >= -50. {
                return Ok(json!({"ok":true,"res":{"hits":[]}}));
            }
            best = Some(db.max(best.unwrap_or(f64::NEG_INFINITY)))
        } else if txt.contains("does not contain any stream")
            || (txt.contains("Video:") && !txt.contains("Audio:"))
        {
            return Ok(none);
        }
    }
    let db = best.ok_or("audio probe failed")?;
    let mut hit = json!({"kind":"silent"});
    if db.is_finite() {
        hit["max_db"] = json!(db)
    }
    Ok(json!({"ok":true,"res":{"hits":[hit]}}))
}
fn round(x: f64) -> f64 {
    format!("{x:.2}").parse().unwrap_or(0.)
}
pub fn frames(ff: &Path, src: &Path, t: &Value) -> Result<Value> {
    let mode = s(t, "mode");
    let mut dur = num(t, "dur", 0.);
    let (mut w, mut h) = (num(t, "w", 0.) as u32, num(t, "h", 0.) as u32);
    if dur <= 0. || w == 0 || h == 0 {
        let i = probe(ff, src)?;
        if dur <= 0. {
            dur = i.dur
        }
        if w == 0 {
            w = i.w
        }
        if h == 0 {
            h = i.h
        }
    }
    if dur <= 0. {
        return Err("duration probe failed".into());
    }
    let fractions = |v: &[f64]| {
        v.iter()
            .map(|x| round((dur * x).max(0.05)))
            .collect::<Vec<_>>()
    };
    let (pts, vf) = match mode {
        "crop" => (
            fractions(&[0.03, 0.15, 0.3, 0.45, 0.6, 0.75, 0.9]),
            "scale='if(gte(iw,ih),min(960,iw),-2)':'if(gte(iw,ih),-2,min(960,ih))'",
        ),
        "autocover" => {
            let mut pts = vec![];
            for x in [
                1.,
                2.,
                3.,
                dur * 0.1,
                dur * 0.2,
                dur * 0.3,
                dur * 0.4,
                dur * 0.5,
            ] {
                if x <= dur - 0.2 && pts.iter().all(|&v: &f64| (x - v).abs() > 0.5) {
                    pts.push(round(x))
                }
            }
            (pts, "scale=360:-2")
        }
        "single" => (vec![round(num(t, "t", 0.).max(0.))], ""),
        _ => (
            if dur <= 6. {
                fractions(&[0.25, 0.55, 0.78, 0.94])
            } else {
                [-5., -3., -1.3, -0.35].map(|x| round(dur + x)).to_vec()
            },
            if h >= w && w > 0 {
                "scale=360:-2"
            } else {
                "scale=480:-2"
            },
        ),
    };
    let grab = |seek: &str, time: &str| -> Result<Vec<u8>> {
        let mut c = command(ff);
        c.args(["-v", "error", seek, time, "-i"])
            .arg(src)
            .args(["-frames:v", "1"]);
        if !vf.is_empty() {
            c.args(["-vf", vf]);
        }
        let r = run(
            c.args([
                "-q:v",
                if mode == "single" { "2" } else { "4" },
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-",
            ]),
            30,
        )?;
        Ok(if r.ok && r.data.ends_with(&[255, 217]) {
            r.data
        } else {
            vec![]
        })
    };
    let mut frames = vec![];
    for x in pts {
        let mut data = grab("-ss", &format!("{x:.2}")).unwrap_or_default();
        if data.is_empty() && x >= dur - 0.6 && mode != "single" {
            data = grab("-sseof", "-0.15").unwrap_or_default()
        }
        if !data.is_empty() {
            frames.push(json!({"t":x,"b64":STANDARD.encode(data)}))
        }
    }
    if frames.is_empty() {
        return Err("frame extraction failed".into());
    }
    Ok(json!({"ok":true,"dur":dur,"w":w,"h":h,"frames":frames}))
}
