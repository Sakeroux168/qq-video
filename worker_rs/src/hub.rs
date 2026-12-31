use crate::*;
use std::{
    collections::{HashMap, VecDeque},
    io::Read,
    sync::{mpsc, RwLock},
    time::Instant,
};

fn url(raw: &str) -> String {
    let raw = raw.trim_end_matches('/');
    if raw.starts_with("http://") || raw.starts_with("https://") {
        raw.into()
    } else {
        format!("http://{raw}")
    }
}
pub fn loopback(raw: &str) -> bool {
    let u = url(raw);
    let addr = u
        .strip_prefix("http://")
        .unwrap_or("")
        .split('/')
        .next()
        .unwrap_or("");
    addr.parse::<std::net::SocketAddr>()
        .is_ok_and(|a| a.ip().is_loopback())
}
fn client() -> Result<ureq::Agent> {
    Ok(ureq::AgentBuilder::new()
        .redirects(0)
        .tls_connector(Arc::new(native_tls::TlsConnector::new()?))
        .build())
}
pub fn bench(t: &Value, prod: bool) -> Result<Value> {
    let url = match s(t, "url") {
        "" => "http://speedtest1.online.sh.cn:8080/speedtest/upload.php",
        u => u,
    };
    if !prod && (!loopback(url) || !url.starts_with("http://")) {
        return Err("test benchmark requires loopback".into());
    }
    let a = client()?;
    let mut ips = vec![];
    if prod && t["probe_ip"] != false {
        let ip = regex_lite::Regex::new(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")?;
        for i in 0..6 {
            let host = ["http://ip.3322.net/", "https://myip.ipip.net/s"][i % 2];
            if let Ok(res) = a.get(host).timeout(Duration::from_secs(4)).call() {
                let mut bytes = Vec::new();
                let _ = res.into_reader().take(128).read_to_end(&mut bytes);
                if let Some(m) = ip.find(&String::from_utf8_lossy(&bytes)) {
                    let x = m.as_str().to_owned();
                    if !ips.contains(&x) {
                        ips.push(x)
                    }
                }
            }
        }
    }
    let threads = int(t, "threads", 16, 1, 24);
    let payload = vec![b'0'; int(t, "chunk_bytes", 1 << 20, 65536, 4 << 20) as usize];
    let duration = Duration::from_secs_f64(num(t, "duration", 12.).clamp(2., 30.));
    thread::sleep(Duration::from_secs_f64(num(t, "delay", 0.).clamp(0., 5.)));
    let start = Instant::now();
    let send = || {
        let mut sent = 0u64;
        while start.elapsed() < duration {
            if a.post(url)
                .timeout(Duration::from_secs(12))
                .set("Content-Type", "application/octet-stream")
                .set("User-Agent", "Mozilla/5.0")
                .send_bytes(&payload)
                .is_ok_and(|r| r.status() == 200)
            {
                sent += payload.len() as u64;
            } else {
                thread::sleep(Duration::from_millis(100))
            }
        }
        sent
    };
    let bytes = thread::scope(|scope| {
        (0..threads)
            .map(|_| scope.spawn(send))
            .collect::<Vec<_>>()
            .into_iter()
            .map(|h| h.join().unwrap_or_default())
            .sum::<u64>()
    });
    let secs = start.elapsed().as_secs_f64().max(0.01);
    let rate = bytes as f64 / secs;
    let round = |n: f64| (n * 100.).round() / 100.;
    Ok(
        json!({"ok":true,"bytes":bytes,"elapsed":round(secs),"mbs":round(rate/1048576.),"mbps":(rate*80./1e6).round()/10.,"public_ips":ips}),
    )
}
#[derive(Clone)]
pub struct Master {
    agent: ureq::Agent,
    base: String,
    token: String,
    id: String,
}
impl Master {
    pub fn new(cfg: &Value, id: String) -> Result<Self> {
        Ok(Self {
            agent: client()?,
            base: url(s(cfg, "master")),
            token: s(cfg, "token").into(),
            id,
        })
    }
    fn request(&self, method: &str, path: &str, secs: u64) -> ureq::Request {
        self.agent
            .request(method, &format!("{}/worker/{path}", self.base))
            .timeout(Duration::from_secs(secs))
            .set("X-QE-Token", &self.token)
    }
    fn post(&self, path: &str, mut body: Value) -> Result<Value> {
        body["worker_id"] = json!(self.id);
        let timeout = match path {
            "complete" => 20,
            "poll" => 12,
            _ => 8,
        };
        let r = self.request("POST", path, timeout).send_json(body)?;
        if r.status() != 200 {
            return Err("unexpected HTTP status".into());
        }
        Ok(serde_json::from_reader(r.into_reader().take(2 << 20))?)
    }
    pub fn binary(&self) -> Result<ureq::Response> {
        let r = self.request("GET", "binary", 180).call()?;
        if r.status() != 200 {
            return Err("download failed".into());
        }
        Ok(r)
    }
    pub fn status(&self, state: &str, detail: &str) {
        let _ = self.post("update_status", json!({"state":state,"detail":detail}));
    }
    fn process(&self, ctx: Context, t: Value) {
        let id = s(&t, "task_id");
        let stage = match s(&t, "kind") {
            "vertical" => "转竖屏中",
            "custom_transcode" => "转码中",
            "outro_cut" => "剪片尾中",
            "blur_video" => "模糊水印中",
            "cut_video" => "剪辑中",
            "audio_check" => "检测音频",
            "extract_frames" => "抽帧中",
            "slim_vertical" => "竖屏瘦身中",
            _ => "处理中",
        };
        let _ = self.post("progress", json!({"task_id":id,"stage":stage}));
        let res = ctx.job(&t);
        for n in 0..3 {
            if n > 0 {
                thread::sleep(Duration::from_secs(2))
            }
            if self
                .post("complete", json!({"task_id":id,"result":res}))
                .is_ok()
            {
                break;
            }
        }
    }
    pub fn serve(
        &self,
        cfg: Value,
        mut ctx: Context,
        host: String,
        gpu: String,
        exe: &Path,
        config: &Path,
    ) -> Result<()> {
        let vert = int(&cfg, "max_vert", 3, 1, 5) as usize;
        let check = int(&cfg, "max_check", 4, 1, 8) as usize;
        let can_update = ctx.prod && cfg["allow_ota"] != false && deploy::installed(exe);
        let name = match s(&cfg, "name") {
            "" => &host,
            x => x,
        };
        let mut info = json!({"name":name,"hostname":host,"pid":std::process::id(),"gpu":gpu,"max_vert":vert,"max_check":check,
            "max_pub":0,"version":"9","can_update":can_update,"exe_sha256":deploy::hash(exe)?});
        let root = Arc::new(RwLock::new(ctx.root.clone()));
        let (tx, rx) = mpsc::channel();
        let (stop, stopped) = mpsc::channel();
        let beat = self.clone();
        let share = root.clone();
        let conf = cfg.clone();
        let prod = ctx.prod;
        let hb = thread::spawn(move || {
            let mut paused = false;
            loop {
                let mut p = share.read().unwrap().clone();
                if !p.is_dir() {
                    p = resolve(&conf, prod);
                    *share.write().unwrap() = p.clone()
                }
                info["share_ok"] = json!(p.is_dir());
                info["share_root"] = json!(p);
                info["paused"] = json!(paused);
                if let Ok(r) = beat.post("heartbeat", info.clone()) {
                    match s(&r, "cmd") {
                        "pause" => paused = true,
                        "resume" => paused = false,
                        _ => (),
                    }
                    if tx.send(r).is_err() {
                        break;
                    }
                }
                if !matches!(
                    stopped.recv_timeout(Duration::from_millis(4500)),
                    Err(mpsc::RecvTimeoutError::Timeout)
                ) {
                    break;
                }
            }
        });
        let mut paused = true;
        let mut connected = false;
        let mut shutdown = false;
        let mut update = None;
        let mut queue: VecDeque<Value> = VecDeque::new();
        let mut running: HashMap<String, (bool, thread::JoinHandle<()>)> = HashMap::new();
        let mut retry_at = Instant::now();
        loop {
            for r in rx.try_iter() {
                if !connected {
                    connected = true;
                    paused = false
                }
                match s(&r, "cmd") {
                    "pause" => paused = true,
                    "resume" => paused = false,
                    "shutdown" => shutdown = true,
                    "update" if can_update => {
                        update = Some(r["update"].clone());
                        self.status("waiting", "等待当前任务结束")
                    }
                    "update" => self.status("failed", "此实例未启用更新"),
                    _ => (),
                }
            }
            running.retain(|_, (_, h)| !h.is_finished());
            let mut slots = [check, vert];
            for (is_heavy, _) in running.values() {
                slots[*is_heavy as usize] -= 1
            }
            while let Some(pos) = queue
                .iter()
                .position(|t| slots[heavy(s(t, "kind")) as usize] > 0)
            {
                let t = queue.remove(pos).unwrap();
                let h = heavy(s(&t, "kind"));
                let worker = self.clone();
                let c = ctx.clone();
                slots[h as usize] -= 1;
                running.insert(
                    s(&t, "task_id").to_owned(),
                    (h, thread::spawn(move || worker.process(c, t))),
                );
            }
            if running.is_empty() && queue.is_empty() {
                if shutdown {
                    break;
                }
                if let Some(meta) = update.take() {
                    if deploy::update(self, &meta, exe, config, &cfg).is_ok() {
                        break;
                    }
                    self.status("failed", "更新校验或替换失败，继续使用原版本")
                }
            }
            if !paused
                && !shutdown
                && update.is_none()
                && running.len() + queue.len() < vert + check + 2
                && Instant::now() >= retry_at
            {
                match self.post("poll", json!({})) {
                    Ok(mut r) => {
                        let t = r["task"].take();
                        let id = s(&t, "task_id");
                        if !id.is_empty()
                            && !running.contains_key(id)
                            && !queue.iter().any(|q| s(q, "task_id") == id)
                        {
                            ctx.root = root.read().unwrap().clone();
                            queue.push_back(t);
                            continue;
                        }
                        retry_at = Instant::now() + Duration::from_millis(250)
                    }
                    Err(_) => retry_at = Instant::now() + Duration::from_secs(3),
                }
            }
            thread::sleep(Duration::from_millis(50))
        }
        let _ = stop.send(());
        let _ = hb.join();
        Ok(())
    }
}
