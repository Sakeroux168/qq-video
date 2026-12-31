# QQ Video 算力子端（Rust）

针对主控 d0e17b9，使用原有 /worker 接口。发布并发固定为 0，拒绝发布任务，不访问账号、发布记录或主控数据库。运行时使用本机 FFmpeg，没有 Python 和 OpenCV 运行依赖。无需更改主控或旧子端。

## 在 Windows 上构建和离线复核

在本目录使用稳定版 Rust 及对应的 Windows 链接工具。首次获取依赖需要访问 Cargo 仓库。只在已经缓存依赖后使用离线选项。Windows 推荐 x86_64-pc-windows-msvc，本次构建验证使用 GNU 目标。GNU 工具链如遇非 ASCII 路径错误，可将工具链及构建目录放在英文路径。

```powershell
cargo fetch --locked
cargo fmt --check
cargo check --locked --offline
cargo build --release --locked --offline
cargo test --locked --offline
$env:QE_TEST_FFMPEG = (Get-Command ffmpeg.exe).Source
cargo test --locked --offline -- --include-ignored
python -I -B tools/compare.py target/release/worker_rs.exe $env:QE_TEST_FFMPEG
```

常规 cargo test 无需 FFmpeg。包含忽略用例时需提供有 libx264、AAC 和 lavfi 的本地 FFmpeg。对照脚本还需要 Python 3.10+、同目录的 ffprobe.exe 和仓库原版 worker_node.py。只调用旧版单项任务函数，不启动旧子端。使用临时目录和 127.0.0.1，不需要真实配对码。Rust 测试本身不读取 QE_DATA_DIR，子进程测试和 Python 对照单独指定临时目录。

- 对照脚本逐项核对 15 组媒体任务的 JSON、文件清单、原片与备份。视频比较流参数、帧数、时长和音轨哈希。多线程编码的 MP4 如有字节差异，进一步要求 SSIM ≥ 0.99。抽帧对比时间戳与 JPEG 内容。第 16 组通过本机回环对比测速字段、字节和速率换算。
- 计时包含 Rust 单次进程启动和额外的输出探测，Python 已加载。短片用时不能代表长期运行吞吐量。
- 手工单项测试可运行 `worker_rs.exe --job C:\scratch\job.json`。传入一份任务 JSON，把素材副本放在紧邻的 media 子目录，输出 job.result.json。仅用 CPU，不加载主控配置。任务会实际修改 media 的内容，请只用副本。
- 测试常驻进程使用 `worker_rs.exe --test --config C:\scratch\worker_config.json --cpu`，需预建同目录 media。主控地址仅接受带端口的 HTTP 回环 IP，忽略配置中的生产素材根目录，使用独立互斥量和 rs_test_ 身份前缀。测试模式关闭迁移、开机启动、更新、直连 NAS、公网探测和外部测速。使用本地盘上的独立目录，勿使用映射盘、链接或目录联接。

## 配置与灰度

普通目录的 worker_rs.exe 默认测试模式，不会自动读取生产配置。正式运行需指定 `--production`。为兼容旧快捷方式，已安装在 %LOCALAPPDATA%\pronporm\pronporm.exe 的副本无参数启动即为正式模式。

正式模式可显式指定 --config。默认依次查找程序目录、当前目录中的 config.json、worker.json、worker_config.json，支持 UTF-8 BOM。沿用 master、token、name、worker_id、share_root、share_unc、max_vert、max_check、ffmpeg、low_priority、no_migrate。仅填局域网配对码。无显式 ID 时按旧版主机名和目录生成。优先使用配置的 FFmpeg，其次为 FFMPEG_PATH、程序目录、_internal、PATH。用 nvidia-smi 检查名称并实际试编一帧，NVENC 不可用时回退 x264。--cpu 可强制 CPU。

1. 首次灰度选一台空闲机器。先暂停并等旧任务完成，备份原程序、配置和启动快捷方式，停掉该机旧版。其他机器可以继续用 Python。同一 Windows 会话的两种正式子端共用旧互斥量。
2. 便携运行可在本地目录用 `worker_rs.exe --production --config .\config.json`，可设置 no_migrate 为 true。换目录时显式保留旧 worker_id，或为新机器指定唯一 ID。只给已知主控和受信任的素材目录授权。
3. 新装可用 `worker_rs.exe --production --install`。正式版从网络盘或旧名 minecraft.exe 启动也会尝试迁移。no_migrate 可关闭。新装复制程序及配置、相邻的 FFmpeg 和 FFprobe，写入当前用户启动目录的 pronporm.lnk，使用系统 PowerShell 创建快捷方式。目标已存在程序或配置时拒绝覆盖。旧机切换请先完整备份，再手动替换已停止的 pronporm.exe，保留原配置。启动失败检查程序目录的 worker_rs.log。
4. 验证一台后再扩大范围。重点检查实际 SMB 权限、映射盘重连、跨盘写回、中文路径、NVENC 驱动、暂停恢复和开机自启。回退时暂停并等任务结束，退出 Rust 子端，恢复备份的程序、配置和快捷方式，只启动原子端。

## 协议和数据保护

所有主控请求带 X-QE-Token，禁用重定向。heartbeat 每轮间隔约 4.5 秒，poll 领单，progress 上报阶段，complete 失败最多尝试三次。pause 停止领新单，resume 恢复，shutdown 等已领任务完成。并发上限沿用 max_vert 1–5 和 max_check 1–8。

- vertical、slim_vertical、custom_transcode、outro_cut、blur_video、cut_video 使用本地临时输出。验证长度和视频信息，再在目标盘暂存并核对写回长度。剪辑和模糊任务保留原片，目标冲突时自动编号，提交失败尝试恢复。竖屏输出和指定的转码目标若已占用会报错，避免覆盖其他视频。竖屏目录内的同名瘦身属于有意的原位替换。keep_orig 为 false 时，转竖屏成功后会删除源文件。
- custom_transcode 直连模式只接受原白名单 `\\10.1.16.9\` 下成对的 unc_src、unc_out。普通任务使用相对路径。禁止路径穿越、盘符注入和途经重解析点。缺源和缺 FFmpeg 分别返回 source_missing、ffmpeg_missing。
- audio_check 检测音轨和静音，extract_frames 支持 crop、autocover、single 和片尾模式。正式 uplink_bench 按旧协议可向外部地址发送测速数据和查询公网 IP，不携带配对码。

## 更新与回退

默认 allow_ota 为 false。只有正式安装路径且显式开启才上报 can_update。主控仅分发一种二进制，混合部署期间不要批量更新。确认主控文件是目标 Rust 版本，建议在子端配置 ota_sha256 固定为通过独立可信渠道核对过的目标文件 SHA-256。每次换版本需更换固定值。接口返回的摘要可校验传输完整性，单独使用无法验证发布者身份。

收到 update 指令后等待任务完成，经 binary 下载并校验大小、响应头和实际 SHA-256，经 update_status 上报进度。旧程序保存在相邻的 pronporm.exe.<时间戳>.bak。系统拒绝替换时报告失败，新进程创建失败尝试恢复。创建成功后仍需在主控核对新 PID 与指纹。如果新程序启动后异常退出，需手动恢复备份。备份不会自动删除。离线测试验证下载和校验，不执行下载内容。
