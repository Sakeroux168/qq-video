use crate::*;
use media::Info;

fn spans(t: &Value) -> String {
    t["spans"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|v| {
            let [a, b] = v.as_array()?.as_slice() else {
                return None;
            };
            let (a, b) = (a.as_f64()?, b.as_f64()?);
            (b > a).then(|| format!("between(t,{a:.2},{b:.2})"))
        })
        .collect::<Vec<_>>()
        .join("+")
}
fn blur(t: &Value, info: &Info) -> Result<String> {
    let boxes = t["boxes"]
        .as_array()
        .filter(|v| !v.is_empty() && v.len() <= 128)
        .ok_or("invalid blur boxes")?;
    let mut graph = format!("[0:v]split={}[base]", boxes.len() + 1);
    for i in 0..boxes.len() {
        graph += &format!("[c{i}]")
    }
    let mut last = "base".to_owned();
    for (i, b) in boxes.iter().enumerate() {
        let r = b["ratio"]
            .as_array()
            .filter(|r| r.len() == 4)
            .ok_or("invalid ratio")?;
        let axis = |n: usize, len: u32| -> Result<(u32, u32)> {
            let x = r[n].as_f64().ok_or("missing position")?;
            let size = r[n + 2].as_f64().ok_or("missing size")?;
            if !(0.0..1.0).contains(&x) || size <= 0. || size > 1. {
                return Err("invalid box".into());
            }
            let margin = size * 0.25 + 6. / len as f64;
            let start = (x - margin).max(0.);
            let even = |v: f64| (v * len as f64) as u32 / 2 * 2;
            let pos = even(start);
            Ok((
                pos,
                even((x + size + margin).min(1.) - start)
                    .max(8)
                    .min(len - pos),
            ))
        };
        let (x, w) = axis(0, info.w)?;
        let (y, h) = axis(1, info.h)?;
        let sigma = (w.min(h) / 3).max(6);
        let mut en = spans(b);
        if !en.is_empty() {
            en = format!(":enable='{en}'")
        }
        graph+=&format!(";[c{i}]crop={w}:{h}:{x}:{y},gblur=sigma={sigma}:steps=2[b{i}];[{last}][b{i}]overlay={x}:{y}{en}[v{i}]");
        last = format!("v{i}");
    }
    Ok(format!("{graph};[{last}]format=yuv420p[out]"))
}
fn custom_filter(t: &Value, i: &Info) -> String {
    if t["enable_resize"] == false {
        return "-vf scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p".into();
    }
    let (mut w, mut h) = (num(t, "w", 0.), num(t, "h", 0.));
    if w <= 0. || h <= 0. {
        w = i.w as f64;
        h = i.h as f64
    }
    let portrait = match s(t, "orientation") {
        "portrait" => true,
        "landscape" => false,
        _ => h > w,
    };
    let (tw, th) = if portrait { (1080, 1920) } else { (1920, 1080) };
    let d = format!("{tw}:{th}");
    if (w / h * th as f64 / tw as f64 - 1.).abs() <= 0.03 {
        format!("-vf scale={d},setsar=1,format=yuv420p")
    } else if matches!(s(t, "bg_style"), "" | "black") {
        format!("-vf scale={d}:force_original_aspect_ratio=decrease,pad={d}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,format=yuv420p")
    } else {
        format!("-filter_complex [0:v]split=2[bg][fg];[bg]scale={d}:force_original_aspect_ratio=increase,crop={d},boxblur=25:5,setsar=1[b];[fg]scale={d}:force_original_aspect_ratio=decrease,setsar=1[f];[b][f]overlay=(W-w)/2:(H-h)/2,format=yuv420p[v] -map [v] -map 0:a?")
    }
}
fn bitrate(i: &Info, cq: u32, slim: bool) -> u32 {
    let high = i.fps >= 45.;
    if slim {
        return if high { 5500 } else { 4500 };
    }
    let (a, b, min, mult) = match cq {
        21 => (6000, 8000, 700, 1.30),
        22 => (5500, 6500, 700, 1.22),
        23 => (5000, 6000, 650, 1.18),
        _ => (4500, 5500, 650, 1.15),
    };
    let hi = if high { b } else { a };
    if i.kbps == 0 {
        return hi;
    }
    ((i.kbps as f64 * mult).round_ties_even() as u32).clamp(min, if cq == 21 { 8000 } else { hi })
}
// Each fragment is generated only from constants and parsed numbers. Paths are separate argv entries.
fn plans(t: &Value, i: &Info) -> Result<(String, Vec<String>, String)> {
    let kind = s(t, "kind");
    let mut enc = vec![];
    let (filter, audio) = match kind {
        "vertical" | "slim_vertical" => {
            let slim = kind == "slim_vertical";
            let cq = int(t, "cq", if slim { 23 } else { 24 }, 21, 24);
            let cap = bitrate(i, cq, slim);
            let rate = format!("-maxrate {cap}k -bufsize {}k", cap * 2);
            let vbr = format!("-rc vbr -cq {cq} -b:v 0 {rate}");
            let aq = if slim {
                "-spatial-aq 1 -aq-strength 8"
            } else {
                "-spatial_aq 1"
            };
            enc.push(format!(
                "h264_nvenc -preset p4 -profile:v high {vbr} {aq} -rc-lookahead 16"
            ));
            enc.push(format!("h264_nvenc -preset fast {vbr}"));
            enc.push(format!(
                "libx264 -preset veryfast -crf {} {rate}",
                (cq - 1).max(if slim { 19 } else { 21 })
            ));
            let f = if slim {
                "-vf scale='min(1080,iw)':'min(1920,ih)':force_original_aspect_ratio=decrease:flags=bicubic,scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1"
            } else {
                "-filter_complex [0:v]scale=1080:-2:flags=bicubic,pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,setsar=1"
            };
            (f.into(), "-pix_fmt yuv420p -c:a copy".into())
        }
        "custom_transcode" => {
            if t["enable_bitrate"] == false {
                enc.push("h264_nvenc -profile:v main -preset p5 -rc vbr -cq 22 -b:v 0".into());
                enc.push("libx264 -profile:v main -preset veryfast -crf 21".into());
            } else {
                let k = int(t, "target_kbps", 6000, 300, 50000);
                let rate = format!("-b:v {k}k -minrate {k}k -maxrate {k}k -bufsize {k}k");
                for p in ["p5", "fast"] {
                    enc.push(format!(
                        "h264_nvenc -profile:v main -preset {p} -rc cbr -cbr 1 {rate}"
                    ))
                }
                enc.push(format!("libx264 -profile:v main -preset veryfast {rate} -x264-params nal-hrd=cbr:force-cfr=1"));
            }
            (
                custom_filter(t, i),
                format!(
                    "-c:a aac -ar 44100 -ac 2 -b:a {}k",
                    int(t, "audio_kbps", 128, 64, 320)
                ),
            )
        }
        "outro_cut" => {
            let end = num(t, "start_sec", 0.);
            if end <= 1. {
                return Err("invalid trim time".into());
            }
            enc.push("h264_nvenc -preset fast -rc vbr -cq 22 -b:v 0".into());
            enc.push("libx264 -preset veryfast -crf 21".into());
            (
                format!("-t {end:.3}"),
                "-pix_fmt yuv420p -c:a aac -b:a 128k".into(),
            )
        }
        "blur_video" | "cut_video" => {
            enc.push("h264_nvenc -preset fast -b:v 6M".into());
            enc.push("libx264 -preset veryfast -crf 20".into());
            if kind == "blur_video" {
                (
                    format!("-filter_complex {} -map [out] -map 0:a?", blur(t, i)?),
                    "-c:a copy".into(),
                )
            } else {
                let e = spans(t);
                if e.is_empty() {
                    return Err("empty cut spans".into());
                }
                (format!("-vf select='not({e})',setpts=N/FRAME_RATE/TB -af aselect='not({e})',asetpts=N/SR/TB"),"-pix_fmt yuv420p -c:a aac -b:a 160k".into())
            }
        }
        _ => return Err("unsupported task".into()),
    };
    Ok((filter, enc, audio))
}
fn render(ff: &Path, nv: bool, t: &Value, src: &Path, tmp: &Path) -> Result<(Info, &'static str)> {
    let (filter, enc, audio) = plans(t, &media::probe(ff, src)?)?;
    let mut last = String::new();
    for e in enc {
        let gpu = e.starts_with("h264_nvenc");
        if gpu && !nv {
            continue;
        }
        let mut c = media::command(ff);
        c.args(["-hide_banner", "-loglevel", "error", "-y", "-i"])
            .arg(src)
            .args(filter.split_whitespace())
            .arg("-c:v")
            .args(e.split_whitespace())
            .args(audio.split_whitespace())
            .args(["-movflags", "+faststart"])
            .arg(tmp);
        let r = media::run(&mut c, if t["kind"] == "outro_cut" { 300 } else { 900 })?;
        if r.ok && tmp.metadata()?.len() >= 1024 {
            if let Ok(info) = media::probe(ff, tmp) {
                if info.w > 0 && info.h > 0 && info.dur > 0. {
                    return Ok((info, if gpu { "显卡 NVENC" } else { "CPU x264" }));
                }
            }
        }
        last = r
            .err
            .chars()
            .rev()
            .take(240)
            .collect::<Vec<_>>()
            .into_iter()
            .rev()
            .collect();
    }
    Err(format!("transcode failed or invalid output: {last}").into())
}
pub fn encode(ctx: &Context, t: &Value, src: &Path, unc: bool) -> Result<Value> {
    let kind = s(t, "kind");
    let dir = src.parent().ok_or("missing parent")?;
    let rel = |p: &Path| {
        p.strip_prefix(&ctx.root)
            .unwrap_or(Path::new(""))
            .to_string_lossy()
            .into_owned()
    };
    let original = src.metadata()?;
    let before = original.len();
    let slim = kind == "slim_vertical";
    let inner = slim && dir.ends_with("竖屏");
    let child = |name: &str| files::join(&ctx.root, &rel(&dir.join(name)));
    let out = match kind {
        "custom_transcode" => {
            let p = if unc {
                files::nas(s(t, "unc_out"))?
            } else {
                files::join(&ctx.root, s(t, "out_rel"))?
            };
            if files::key(&p) == files::key(src)
                || !p.extension().is_some_and(|e| e.eq_ignore_ascii_case("mp4"))
            {
                return Err("invalid output".into());
            }
            p
        }
        "vertical" | "slim_vertical" if !inner => child("竖屏")?
            .join(src.file_name().unwrap())
            .with_extension("mp4"),
        _ => src.with_extension("mp4"),
    };
    let temp = tempfile::tempdir()?;
    let local = temp.path().join("video.mp4");
    let (info, encoder) = render(&ctx.ff, ctx.nv, t, src, &local)?;
    let after = local.metadata()?.len();
    let min_save = num(t, "min_save_ratio", 0.2);
    if slim && min_save > 0. && after as f64 > before as f64 * (1. - min_save) {
        return Ok(
            json!({"ok":true,"slimmed":false,"out_rel":rel(src),"orig_bytes":before,"new_bytes":after}),
        );
    }
    let stage = files::stage(&local, &out)?;
    let current = src.metadata()?;
    if current.len() != before || current.modified()? != original.modified()? {
        return Err("source changed while encoding".into());
    }
    if matches!(kind, "outro_cut" | "blur_video" | "cut_video") {
        let backup = child(match kind {
            "outro_cut" => "结尾原片",
            "cut_video" => "广告原片",
            _ => "水印原片",
        })?;
        let (dst, bak) = files::commit(src, &stage, &out, &backup)?;
        let mut res = json!({"ok":true,"out_rel":rel(&dst)});
        res[if kind == "outro_cut" {
            "bak_rel"
        } else {
            "orig_rel"
        }] = json!(rel(&bak));
        return Ok(res);
    }
    if inner && files::key(src) == files::key(&out) {
        files::retry(|| fs::rename(&stage, &out))?;
    } else {
        files::exclusive(&stage, &out)?
    }
    if kind == "custom_transcode" {
        return Ok(
            json!({"ok":true,"out_rel":if unc{String::new()}else{rel(&out)},"unc_out":if unc{out.to_string_lossy().into_owned()}else{String::new()},
            "new_w":info.w,"new_h":info.h,"new_kbps":info.kbps,"new_bytes":after,"encoder":encoder}),
        );
    }
    if slim {
        if !inner {
            for ext in ["jpg", "jpeg", "png", "webp"] {
                let cover = src.with_extension(ext);
                let dest = out.with_extension(ext);
                if cover.is_file() && !dest.exists() && files::join(&ctx.root, &rel(&cover)).is_ok()
                {
                    if let Ok(tmp) = files::stage(&cover, &dest) {
                        let _ = files::exclusive(&tmp, &dest);
                    }
                }
            }
        }
        return Ok(
            json!({"ok":true,"slimmed":true,"out_rel":rel(&out),"orig_rel":rel(src),"orig_bytes":before,"new_bytes":after}),
        );
    }
    let mut orig = rel(src);
    if t["keep_orig"] == false && files::retry(|| fs::remove_file(src)).is_ok() {
        orig.clear()
    }
    Ok(json!({"ok":true,"out_rel":rel(&out),"orig_rel":orig}))
}
#[test]
fn caps_and_graphs() {
    let info = Info {
        w: 1920,
        h: 1080,
        kbps: 10000,
        ..Info::default()
    };
    assert_eq!(bitrate(&info, 21, false), 8000);
    assert_eq!(bitrate(&info, 24, false), 4500);
    assert!(plans(&json!({"kind":"cut_video","spans":[[2,1]]}), &info).is_err());
    assert!(
        custom_filter(&json!({"orientation":"portrait","bg_style":"blur"}), &info)
            .contains("boxblur")
    );
    assert_eq!(
        plans(&json!({"kind":"vertical"}), &info).unwrap().1.len(),
        3
    );
}
