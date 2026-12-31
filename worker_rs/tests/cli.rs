use serde_json::{json, Value};
use std::{
    fs,
    io::{BufRead, BufReader, Read, Write},
    net::TcpListener,
    process::Command,
    thread,
    time::{Duration, Instant},
};

#[test]
fn test_mode_uses_only_loopback_and_scratch() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path();
    let server = TcpListener::bind("127.0.0.1:0").unwrap();
    server.set_nonblocking(true).unwrap();
    let config = root.join("worker_config.json");
    fs::create_dir(root.join("media")).unwrap();
    let cfg = json!({"master":server.local_addr().unwrap().to_string(),"name":"测试","token":"dummy",
        "worker_id":"legacy","max_vert":"2","max_pub":4,"allow_ota":true,"share_root":"ignored"});
    fs::write(&config, format!("\u{feff}{cfg}")).unwrap();
    let mut child = Command::new(env!("CARGO_BIN_EXE_worker_rs"))
        .args(["--test", "--cpu", "--config"])
        .arg(&config)
        .env("LOCALAPPDATA", root)
        .env("APPDATA", root)
        .env("QE_DATA_DIR", root.join("data"))
        .current_dir(root)
        .spawn()
        .unwrap();
    let start = Instant::now();
    let result = std::panic::catch_unwind(|| {
        let mut conn = loop {
            if let Ok((conn, _)) = server.accept() {
                break conn;
            }
            assert!(start.elapsed().as_secs() < 10, "no initial heartbeat");
            thread::sleep(Duration::from_millis(30));
        };
        conn.set_nonblocking(false).unwrap();
        conn.set_read_timeout(Some(Duration::from_secs(3))).unwrap();
        let mut r = BufReader::new(&conn);
        let mut len = 0;
        let mut first = String::new();
        r.read_line(&mut first).unwrap();
        assert!(first.starts_with("POST /worker/heartbeat "));
        loop {
            let mut h = String::new();
            r.read_line(&mut h).unwrap();
            if h.trim().is_empty() {
                break;
            }
            if let Some(value) = h.to_lowercase().strip_prefix("content-length:") {
                len = value.trim().parse().unwrap()
            }
        }
        let mut body = vec![0; len];
        r.read_exact(&mut body).unwrap();
        let v: Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(v["name"], "测试");
        assert_eq!(v["worker_id"], "rs_test_legacy");
        assert_eq!(v["max_vert"], 2);
        assert_eq!(v["max_pub"], 0);
        assert_eq!(v["can_update"], false);
        assert_eq!(v["share_ok"], true);
        assert_eq!(v["exe_sha256"].as_str().unwrap().len(), 64);
        assert!(!v.to_string().contains("dummy"));
        let shutdown = json!({"ok":true,"cmd":"shutdown"}).to_string();
        write!(
            conn,
            "HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: {}\r\n\r\n{shutdown}",
            shutdown.len()
        )
        .unwrap();
    });
    while result.is_ok() && child.try_wait().unwrap().is_none() && start.elapsed().as_secs() < 15 {
        thread::sleep(Duration::from_millis(30))
    }
    if child.try_wait().unwrap().is_none() {
        let _ = child.kill();
    }
    let status = child.wait().unwrap();
    result.unwrap();
    assert!(status.success());
    assert!(!root.join("pronporm").exists());
}
