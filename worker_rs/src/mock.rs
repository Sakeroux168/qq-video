//! Only loopback and temporary directories. No user configuration is loaded.
use crate::*;
use std::{
    io::{BufRead, BufReader, Read, Write},
    net::TcpListener,
    sync::atomic::{AtomicBool, Ordering},
};

struct Mock {
    url: String,
    stop: Arc<AtomicBool>,
    handle: Option<thread::JoinHandle<()>>,
}
impl Drop for Mock {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
        if let Some(h) = self.handle.take() {
            h.join().unwrap()
        }
    }
}
impl Mock {
    fn new(mut reply: impl FnMut(&str, Value) -> (u16, String, Vec<u8>) + Send + 'static) -> Self {
        let server = TcpListener::bind("127.0.0.1:0").unwrap();
        server.set_nonblocking(true).unwrap();
        let url = format!("http://{}", server.local_addr().unwrap());
        let stop = Arc::new(AtomicBool::new(false));
        let done = stop.clone();
        let handle = thread::spawn(move || {
            while !done.load(Ordering::Relaxed) {
                let Ok((mut conn, _)) = server.accept() else {
                    thread::sleep(Duration::from_millis(5));
                    continue;
                };
                conn.set_nonblocking(false).unwrap();
                conn.set_read_timeout(Some(Duration::from_secs(4))).unwrap();
                let mut reader = BufReader::new(&conn);
                let mut first = String::new();
                reader.read_line(&mut first).unwrap();
                let path = first.split_whitespace().nth(1).unwrap();
                let mut size = 0;
                let mut auth = false;
                loop {
                    let mut header = String::new();
                    reader.read_line(&mut header).unwrap();
                    if header.trim().is_empty() {
                        break;
                    }
                    let lower = header.to_lowercase();
                    if let Some(n) = lower.strip_prefix("content-length:") {
                        size = n.trim().parse().unwrap()
                    }
                    if lower.trim() == "x-qe-token: dummy" {
                        auth = true
                    }
                }
                assert_eq!(auth, path.starts_with("/worker/"));
                assert_eq!(first.starts_with("GET "), path == "/worker/binary");
                let mut body = vec![0; size];
                reader.read_exact(&mut body).unwrap();
                let obj = if body.is_empty() || path == "/upload" {
                    Value::Null
                } else {
                    serde_json::from_slice(&body).unwrap()
                };
                let (status, headers, data) = reply(path, obj);
                write!(conn,"HTTP/1.1 {status} Test\r\nConnection: close\r\nContent-Length: {}\r\n{headers}\r\n",data.len()).unwrap();
                conn.write_all(&data).unwrap()
            }
        });
        Self {
            url,
            stop,
            handle: Some(handle),
        }
    }
    fn cfg(&self) -> Value {
        json!({"master":self.url,"token":"dummy","max_vert":9,"max_check":2})
    }
    fn master(&self) -> hub::Master {
        hub::Master::new(&self.cfg(), "test".into()).unwrap()
    }
}
#[test]
fn poll_progress_retry_pause_shutdown() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let (tx, rx) = std::sync::mpsc::channel();
    let mut beats = 0;
    let mut progress = 0;
    let mut attempts = 0;
    let mut issued = false;
    let server = Mock::new(move |path, req| {
        assert_eq!(req["worker_id"], "test");
        let v = match path {
            "/worker/heartbeat" => {
                beats += 1;
                assert_eq!(req["max_pub"], 0);
                assert_eq!(req["max_vert"], 5);
                assert_eq!(req["can_update"], false);
                assert_eq!(req["version"], "9");
                match beats {
                    1 => json!({"cmd":"pause"}),
                    2 => {
                        assert_eq!(req["paused"], true);
                        json!({"cmd":"resume"})
                    }
                    _ if attempts >= 2 => json!({"cmd":"shutdown"}),
                    _ => json!({}),
                }
            }
            "/worker/poll" => {
                assert!(beats >= 2);
                if issued {
                    json!({"task":null})
                } else {
                    issued = true;
                    json!({"task":{"task_id":"t","kind":"vertical","rel_path":"missing.mov"}})
                }
            }
            "/worker/progress" => {
                progress += 1;
                assert_eq!(req["task_id"], "t");
                json!({"ok":true})
            }
            "/worker/complete" => {
                attempts += 1;
                assert_eq!(req["result"]["error_code"], "source_missing");
                if attempts == 1 {
                    return (503, String::new(), vec![]);
                }
                tx.send((progress, attempts)).unwrap();
                json!({"ok":true})
            }
            _ => panic!("unexpected route"),
        };
        (200, String::new(), v.to_string().into_bytes())
    });
    let ctx = Context {
        root: dir.path().into(),
        ff: PathBuf::new(),
        nv: false,
        prod: false,
    };
    let cfg = server.cfg();
    let master = server.master();
    let exe = dir.path().join("dummy");
    fs::write(&exe, b"exe")?;
    let (finished, wait) = std::sync::mpsc::channel();
    thread::spawn(move || {
        finished
            .send(master.serve(cfg, ctx, "host".into(), "CPU".into(), &exe, &exe))
            .unwrap()
    });
    wait.recv_timeout(Duration::from_secs(15))??;
    assert_eq!(rx.try_recv()?, (1, 2));
    Ok(())
}
#[test]
fn benchmark_no_token() -> Result<()> {
    let server = Mock::new(|p, _| {
        assert_eq!(p, "/upload");
        thread::sleep(Duration::from_millis(40));
        (200, String::new(), vec![])
    });
    let result = hub::bench(
        &json!({"url":format!("{}/upload",server.url),"duration":2,"threads":1,"chunk_bytes":65536}),
        false,
    )?;
    assert!(result["bytes"].as_u64().unwrap() > 0);
    assert_eq!(result["public_ips"], json!([]));
    Ok(())
}
#[test]
fn verify_without_executing() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let good = b"sample";
    let expected = format!("{:x}", sha2::Sha256::digest(good));
    for (data, size, header, ok) in [
        (&good[..], 6, &expected[..], true),
        (b"broken", 6, &expected, false),
        (good, 5, &expected, false),
        (good, 6, "wrong", false),
    ] {
        let header = format!("X-File-SHA256: {header}\r\n");
        let body = data.to_vec();
        let server = Mock::new(move |path, req| match path {
            "/worker/binary" => (200, header.clone(), body.clone()),
            "/worker/update_status" => {
                assert_eq!(req["state"], "verifying");
                (200, String::new(), b"{}".to_vec())
            }
            _ => panic!("unexpected route"),
        });
        let actual = deploy::download(
            &server.master(),
            &json!({"sha256":expected,"size":size}),
            dir.path(),
        );
        assert_eq!(actual.is_ok(), ok);
    }
    assert_eq!(fs::read_dir(dir.path())?.count(), 0);
    Ok(())
}
#[test]
#[ignore = "requires QE_TEST_FFMPEG pointing to a local FFmpeg"]
fn offline_media() -> Result<()> {
    let ff = env::var_os("QE_TEST_FFMPEG").ok_or("missing QE_TEST_FFMPEG")?;
    let dir = tempfile::tempdir()?;
    let ff = PathBuf::from(ff);
    let src = dir.path().join("source.mov");
    assert!(media::run(media::command(&ff).args("-v error -f lavfi -i testsrc2=size=320x180:rate=10 -f lavfi -i anullsrc -t 2 -c:v libx264 -c:a aac".split_whitespace()).arg(&src),30)?.ok);
    let ctx = Context {
        root: dir.path().to_owned(),
        ff,
        nv: false,
        prod: false,
    };
    for kind in [
        "vertical",
        "custom_transcode",
        "outro_cut",
        "audio_check",
        "extract_frames",
        "slim_vertical",
        "blur_video",
        "cut_video",
    ] {
        let path = format!("{kind}.mov");
        fs::copy(&src, dir.path().join(&path))?;
        let task = json!({"kind":kind,"rel_path":path,"out_rel":"custom.mp4","enable_resize":false,
            "start_sec":1.5,"mode":"single","min_save_ratio":0,"spans":[[0.5,0.8]],"boxes":[{"ratio":[0.1,0.1,0.3,0.2]}]});
        let r = ctx.job(&task);
        assert_eq!(r["ok"], true, "{kind} {:?}", r["error"]);
        if heavy(kind) {
            assert!(dir.path().join(s(&r, "out_rel")).is_file())
        }
        if kind == "audio_check" {
            assert_eq!(r["res"]["hits"][0]["kind"], "silent")
        }
        if kind == "extract_frames" {
            assert!(s(&r["frames"][0], "b64").starts_with("/9j/"))
        }
    }
    Ok(())
}
