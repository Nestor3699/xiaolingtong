#!/usr/bin/env python3
"""IP 变化、睡醒与广播发送口失效（Errno 49 / EADDRNOTAVAIL）端到端验证。

覆盖五种真实坏法：
1. 发送广播时旧 send_sock 报 EADDRNOTAVAIL（macOS Errno 49）：立刻关闭旧口、刷新地址、重建发送口，并用新 IP 重发一次，对端收到带新 IP 的有效签名包；监听口 disc.sock 不能被误关。
2. 连续并发调用 announce 与 rebind_sender：不抛 EBADF，旧 send_sock 全部关闭不泄漏；回环地址（send_sock is disc.sock）重绑不误关 disc.sock。
3. 启动时 config.json 残留早已失效的旧局域网 IP（ip_auto=True）：自动纠正为当前网卡地址，config.json、runtime.json 和状态页一致。
4. 运行中路由器换 IP（兼换网卡和定向广播）：config.json、runtime.json、状态页 /api/panel、disc.send_sock 全部同步更新，旧 send_sock 被关闭，对端收到带新 IP 的 online 广播。
5. 显式 --bind 127.0.0.1：绝不被 choose_lan() 覆盖。
"""

from __future__ import annotations

import argparse
import errno
import json
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Fail, fresh, say, wait_for  # noqa: E402

from xlt import daemon, discovery  # noqa: E402
from xlt.crypto import verify_obj  # noqa: E402
from xlt.netinfo import Iface, NetChoice, classify  # noqa: E402
from xlt.store import Home, init_home, load_config, peer_cert, save_config  # noqa: E402

WORK = Path(__file__).resolve().parent / "work-ip-change"


def make_choice(ip: str, name: str = "en0", prefix: int = 23, broadcast: str = "192.168.1.255") -> NetChoice:
    iface = classify(Iface(name=name, ip=ip, prefix=prefix, broadcast=broadcast, up=True))
    lo = classify(Iface(name="lo0", ip="127.0.0.1", prefix=8, up=True))
    return NetChoice(
        ip=ip,
        iface=iface,
        broadcasts=[iface.broadcast, "255.255.255.255"],
        listen_ip="0.0.0.0",
        all_ifaces=[lo, iface],
        default_route_if=name,
        bound_broadcast=True,
    )


class StaleAddrSocket:
    """模拟 macOS 换 IP 后绑在旧地址上的 UDP 套接字：每次 sendto 报 Errno 49。"""

    def __init__(self, err: int = errno.EADDRNOTAVAIL):
        self.err = err
        self.closed = False
        self.attempts = 0

    def sendto(self, _data: bytes, _dest):
        self.attempts += 1
        if self.closed:
            raise OSError(errno.EBADF, "Bad file descriptor")
        raise OSError(self.err, "Can't assign requested address")

    def close(self) -> None:
        self.closed = True


class TrackingUdpSocket:
    """包一层真实 UDP socket，用来确认旧发送口被关闭、且发包真正到达对端。"""

    def __init__(self, bound_label: str):
        self.bound_label = bound_label
        self.closed = False
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)

    def sendto(self, data: bytes, dest):
        if self.closed:
            raise OSError(errno.EBADF, "Bad file descriptor")
        return self._sock.sendto(data, dest)

    def close(self) -> None:
        self.closed = True
        try:
            self._sock.close()
        except OSError:
            pass


def recv_packet(sock: socket.socket, timeout: float = 5.0) -> dict | None:
    sock.settimeout(timeout)
    try:
        raw, _src = sock.recvfrom(8192)
    except socket.timeout:
        return None
    return json.loads(raw.decode("utf-8"))


def _free_port(proto: str = "tcp") -> int:
    kind = socket.SOCK_STREAM if proto == "tcp" else socket.SOCK_DGRAM
    with socket.socket(socket.AF_INET, kind) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_discovery_eaddrnotavail_self_heal(work: Path) -> None:
    home = Home(work / "disc-heal")
    init_home(home, "nes-mac", "nes", "Nes")
    peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    peer.bind(("127.0.0.1", 0))
    peer_port = peer.getsockname()[1]

    cfg = load_config(home)
    cfg.update(
        {
            "bind_ip": "127.0.0.1",
            "announce_ip": "192.168.0.150",
            "udp_port": _free_port("udp"),
            "tcp_port": _free_port("tcp"),
            "panel_port": _free_port("tcp"),
            "heartbeat_s": 60,
            "announce_targets": [f"127.0.0.1:{peer_port}"],
        }
    )
    save_config(home, cfg)

    logs: list[str] = []
    rebound_socks: list[TrackingUdpSocket] = []
    refreshed = []

    def on_refresh():
        refreshed.append(True)
        disc.cfg["bind_ip"] = "192.168.0.182"
        disc.cfg["announce_ip"] = "192.168.0.182"
        disc.rebind_sender("192.168.0.182", make_choice("192.168.0.182"))

    disc = discovery.Discovery(home, logs.append, lambda _name: None, on_ip_refresh=on_refresh)

    def fake_open_send(ip: str, recv_sock: socket.socket):
        if not ip or ip.startswith("127."):
            return recv_sock
        s = TrackingUdpSocket(ip)
        rebound_socks.append(s)
        return s

    disc._open_send_sock = fake_open_send  # type: ignore[method-assign]
    disc.start()
    try:
        wait_for(lambda: disc.ready.is_set(), 5, "Discovery 未就绪")
        if disc.sock is None:
            raise Fail("Discovery 监听套接字未打开")
        # 清空上线包
        while recv_packet(peer, timeout=0.15) is not None:
            pass

        # 注入已失效的旧地址发送口（模拟 macOS 换 IP 后的 Errno 49）
        prev_sock = disc.send_sock
        stale = StaleAddrSocket(errno.EADDRNOTAVAIL)
        disc.send_sock = stale  # type: ignore[assignment]
        if prev_sock is not None and prev_sock is not disc.sock:
            prev_sock.close()
        disc.cfg["announce_ip"] = "192.168.0.150"
        disc.cfg["bind_ip"] = "192.168.0.150"

        # 触发一次心跳发送：应捕获 Errno 49 -> 刷新并重建发送口 -> 用新 IP 重发一次
        disc._send_many("heartbeat", 1, None)

        got = recv_packet(peer, timeout=3.0)
        if got is None:
            raise Fail("Errno 49 发生后未自动重建发送口并补发，对端未收到心跳包；日志：" + "\n".join(logs[-10:]))
        if not refreshed:
            raise Fail("Errno 49 发生后未调用 on_ip_refresh")
        if not stale.closed:
            raise Fail("旧的失效 send_sock 未关闭")
        if disc.sock.fileno() == -1:
            raise Fail("重建 send_sock 时误关了监听口 disc.sock")
        cert = peer_cert(home, "nes-mac")
        if cert is None or not verify_obj(cert, got):
            raise Fail("重发后的心跳包签名无效")
        if got.get("ip") != "192.168.0.182":
            raise Fail(f"重发的心跳包仍带着旧 IP：{got.get('ip')}，期望 192.168.0.182")

        # 再发一次心跳，不应再出现 Errno 49，且对端继续正常收到
        before_logs = len(logs)
        disc._send_many("heartbeat", 1, None)
        got2 = recv_packet(peer, timeout=3.0)
        if got2 is None or got2.get("ip") != "192.168.0.182":
            raise Fail(f"恢复后的第二次心跳未到达或 IP 不对：{got2}")
        new_logs = "\n".join(logs[before_logs:])
        if "49" in new_logs or "Can't assign" in new_logs or "失败" in new_logs:
            raise Fail("恢复后仍在报错：\n" + new_logs)

        # 验证并发 rebind_sender + announce 不抛 EBADF、不泄漏旧口、不误关回环 recv_sock
        errors: list[Exception] = []

        def spam_send():
            try:
                for _ in range(15):
                    disc._send_many("heartbeat", 1, None)
            except Exception as exc:
                errors.append(exc)

        def spam_rebind():
            try:
                for idx in range(10):
                    ip = "192.168.0.182" if idx % 2 == 0 else "192.168.0.183"
                    disc.rebind_sender(ip, make_choice(ip))
                    time.sleep(0.01)
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=spam_send)
        t2 = threading.Thread(target=spam_rebind)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        if errors:
            raise Fail(f"并发发送与重建出现异常：{errors}")
        # 除当前仍在用的那一个，之前所有 TrackingUdpSocket 必须都已关闭
        open_tracking = [s for s in rebound_socks if not s.closed]
        if len(open_tracking) != 1 or open_tracking[0] is not disc.send_sock:
            raise Fail(f"旧发送口泄漏或当前口状态不对：open={len(open_tracking)}")
        # 切到 127.0.0.1 回环时 send_sock 回到 disc.sock，再重绑绝不能误关 disc.sock
        disc.rebind_sender("127.0.0.1")
        if disc.send_sock is not disc.sock or disc.sock.fileno() == -1:
            raise Fail("切回 127.0.0.1 后应共用 disc.sock 且保持打开")
        disc.rebind_sender("192.168.0.182", make_choice("192.168.0.182"))
        if disc.sock.fileno() == -1:
            raise Fail("从回环切回局域网 IP 时误关了 disc.sock")
        say("场景 1 & 2 通过：Errno 49 立刻自愈并用新 IP 重发；并发重建无 EBADF、无 socket 泄漏、不误关监听口")
    finally:
        disc.stop.set()
        disc.join(timeout=5)
        peer.close()


def test_daemon_startup_and_runtime_ip_change(work: Path) -> None:
    home = Home(work / "daemon-ip")
    init_home(home, "nes-mac", "nes", "Nes")
    peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    peer.bind(("127.0.0.1", 0))
    peer_port = peer.getsockname()[1]

    tcp_port, udp_port, panel_port = _free_port("tcp"), _free_port("udp"), _free_port("tcp")
    # 启动前故意写入已经失效的旧 IP 192.168.0.111，验证启动时 ip_auto 会自动纠偏
    cfg = load_config(home)
    cfg.update(
        {
            "bind_ip": "192.168.0.111",
            "announce_ip": "192.168.0.111",
            "tcp_port": tcp_port,
            "udp_port": udp_port,
            "panel_port": panel_port,
            "heartbeat_s": 60,
            "ip_auto": True,
            "announce_targets": [f"127.0.0.1:{peer_port}"],
        }
    )
    save_config(home, cfg)

    current_choice = {"value": make_choice("192.168.0.150", name="en0", prefix=24, broadcast="192.168.0.255")}
    created_socks: list[TrackingUdpSocket] = []

    orig_daemon_choose = daemon.choose_lan
    orig_disc_choose = discovery.choose_lan
    orig_open_send = discovery.Discovery._open_send_sock
    orig_clock_check = getattr(daemon, "CLOCK_CHECK_S", None)
    import signal as _signal

    orig_signal_fn = _signal.signal

    def fake_choose():
        return current_choice["value"]

    def fake_open_send(self, ip: str, recv_sock: socket.socket):
        if not ip or ip.startswith("127."):
            return recv_sock
        s = TrackingUdpSocket(ip)
        created_socks.append(s)
        return s

    daemon.choose_lan = fake_choose
    discovery.choose_lan = fake_choose
    discovery.Discovery._open_send_sock = fake_open_send  # type: ignore[method-assign]
    if hasattr(daemon, "CLOCK_CHECK_S"):
        daemon.CLOCK_CHECK_S = 0.4
    # 在后台线程里跑 serve() 时忽略 signal.signal 注册（主线程外注册会抛 ValueError）
    _signal.signal = lambda *a, **k: None  # type: ignore[assignment]

    ns = argparse.Namespace(
        bind=None,
        ip=None,
        no_ip_auto=False,
        tcp_port=tcp_port,
        udp_port=udp_port,
        panel_port=panel_port,
        heartbeat=60,
        announce=None,
    )
    thread_err: list[BaseException] = []

    def runner():
        try:
            daemon.serve(home, ns)
        except BaseException as exc:
            thread_err.append(exc)

    th = threading.Thread(target=runner, daemon=True)
    th.start()

    def panel_get() -> dict:
        with urllib.request.urlopen(f"http://127.0.0.1:{panel_port}/api/panel", timeout=2) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def shutdown_panel() -> None:
        req = urllib.request.Request(
            f"http://127.0.0.1:{panel_port}/local/shutdown",
            data=b"{}",
            headers={"Content-Type": "application/json", "X-Xlt-Panel": "1", "Host": f"127.0.0.1:{panel_port}"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=3).read()
        except Exception:
            pass

    try:
        wait_for(lambda: (home.root / "runtime.json").exists() and bool(json.loads((home.root / "runtime.json").read_text()).get("pid")), 10, "daemon 未启动")
        if thread_err:
            raise Fail(f"daemon 启动异常：{thread_err[0]}")

        # 3a. 启动纠偏检查：192.168.0.111 -> 192.168.0.150
        rt0 = json.loads((home.root / "runtime.json").read_text(encoding="utf-8"))
        cfg0 = load_config(home)
        panel0 = panel_get()
        if cfg0.get("bind_ip") != "192.168.0.150" or cfg0.get("announce_ip") != "192.168.0.150":
            raise Fail(f"启动时未纠正失效旧 IP：{cfg0.get('bind_ip')} / {cfg0.get('announce_ip')}")
        if rt0.get("bind") != "192.168.0.150" or rt0.get("announce_ip") != "192.168.0.150":
            raise Fail(f"启动时 runtime.json 地址不对：{rt0}")
        if panel0.get("ip") != "192.168.0.150":
            raise Fail(f"启动时状态页 IP 不对：{panel0.get('ip')}")

        first_pkt = recv_packet(peer, timeout=5.0)
        if first_pkt is None or first_pkt.get("ip") != "192.168.0.150":
            raise Fail(f"启动广播包未收到或 IP 不对：{first_pkt}")
        # 排空剩余启动包
        while recv_packet(peer, timeout=0.3) is not None:
            pass
        if not created_socks:
            raise Fail("启动时未创建初始 send_sock")
        initial_sock = created_socks[-1]
        if initial_sock.bound_label != "192.168.0.150":
            raise Fail(f"初始 send_sock 绑错地址：{initial_sock.bound_label}")
        say("场景 3a 通过：启动时自动将已失效的旧 IP 192.168.0.111 纠偏为 192.168.0.150")

        # 3b. 运行中切换 IP 与网卡：192.168.0.150 (en0 /24) -> 192.168.0.182 (en4 /23)
        current_choice["value"] = make_choice("192.168.0.182", name="en4", prefix=23, broadcast="192.168.1.255")

        # 等 daemon 检测到 IP 变化（如果支持 CLOCK_CHECK_S 则 <2s，否则最多等 20s）
        wait_for(
            lambda: load_config(home).get("announce_ip") == "192.168.0.182",
            20.0,
            "运行中换 IP 后 config.json 未更新到 192.168.0.182",
        )
        wait_for(
            lambda: initial_sock.closed,
            5.0,
            "运行中换 IP 后旧的 send_sock 未被关闭重建（这正是导致 Errno 49 死循环的根因）",
        )
        wait_for(
            lambda: json.loads((home.root / "runtime.json").read_text(encoding="utf-8")).get("announce_ip") == "192.168.0.182",
            5.0,
            "运行中换 IP 后 runtime.json 未更新为新 IP",
        )
        rt1 = json.loads((home.root / "runtime.json").read_text(encoding="utf-8"))
        if rt1.get("bind") != "192.168.0.182" or rt1.get("iface") != "en4" or "192.168.1.255" not in (rt1.get("broadcasts") or []):
            raise Fail(f"runtime.json 网卡/广播未同步更新：{rt1}")
        panel1 = panel_get()
        if panel1.get("ip") != "192.168.0.182":
            raise Fail(f"状态页未更新为新 IP：{panel1.get('ip')}")

        # 对端必须收到新 IP 的 online 包，且新 send_sock 绑在 192.168.0.182
        got_new = None
        deadline = time.time() + 5.0
        while time.time() < deadline:
            pkt = recv_packet(peer, timeout=0.5)
            if pkt and pkt.get("type") == "online" and pkt.get("ip") == "192.168.0.182":
                got_new = pkt
                break
        if got_new is None:
            raise Fail("运行中换 IP 后，对端未收到带新 IP 192.168.0.182 的 online 广播")
        cert = peer_cert(home, "nes-mac")
        if cert is None or not verify_obj(cert, got_new):
            raise Fail("换 IP 后的 online 广播签名校验失败")
        if created_socks[-1].bound_label != "192.168.0.182" or created_socks[-1].closed:
            raise Fail("新 send_sock 未绑定到 192.168.0.182 或状态异常")
        say("场景 3b 通过：运行中换 IP 后旧口关闭、新口绑到新 IP、runtime.json 与状态页同步、对端收到新 IP 上线广播")
    finally:
        shutdown_panel()
        th.join(timeout=8)
        peer.close()
        daemon.choose_lan = orig_daemon_choose
        discovery.choose_lan = orig_disc_choose
        discovery.Discovery._open_send_sock = orig_open_send  # type: ignore[method-assign]
        if orig_clock_check is not None:
            daemon.CLOCK_CHECK_S = orig_clock_check
        _signal.signal = orig_signal_fn  # type: ignore[assignment]
        for s in created_socks:
            s.close()


def test_explicit_bind_not_overwritten(work: Path) -> None:
    home = Home(work / "explicit-bind")
    init_home(home, "nes-mac", "nes", "Nes")
    tcp_port, udp_port, panel_port = _free_port("tcp"), _free_port("udp"), _free_port("tcp")
    peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    peer.bind(("127.0.0.1", 0))
    peer_port = peer.getsockname()[1]

    orig_daemon_choose = daemon.choose_lan
    orig_clock_check = getattr(daemon, "CLOCK_CHECK_S", None)
    import signal as _signal

    orig_signal_fn = _signal.signal
    daemon.choose_lan = lambda: make_choice("192.168.0.182")
    if hasattr(daemon, "CLOCK_CHECK_S"):
        daemon.CLOCK_CHECK_S = 0.3
    _signal.signal = lambda *a, **k: None  # type: ignore[assignment]

    ns = argparse.Namespace(
        bind="127.0.0.1",
        ip="127.0.0.1",
        no_ip_auto=False,
        tcp_port=tcp_port,
        udp_port=udp_port,
        panel_port=panel_port,
        heartbeat=60,
        announce=[f"127.0.0.1:{peer_port}"],
    )
    th = threading.Thread(target=lambda: daemon.serve(home, ns), daemon=True)
    th.start()
    try:
        wait_for(lambda: (home.root / "runtime.json").exists() and bool(json.loads((home.root / "runtime.json").read_text()).get("pid")), 10, "explicit-bind daemon 未启动")
        pkt = recv_packet(peer, timeout=5.0)
        if pkt is None or pkt.get("ip") != "127.0.0.1":
            raise Fail(f"显式 --bind 127.0.0.1 时单播目标未收到上线包（可能被 255.255.255.255 的 Errno 49 中断）：{pkt}")
        time.sleep(0.8)
        cfg = load_config(home)
        rt = json.loads((home.root / "runtime.json").read_text(encoding="utf-8"))
        if cfg.get("bind_ip") != "127.0.0.1" or rt.get("bind") != "127.0.0.1":
            raise Fail(f"显式 --bind 127.0.0.1 被错误改写：cfg={cfg.get('bind_ip')} rt={rt.get('bind')}")
        say("场景 4 通过：显式 --bind 127.0.0.1 不被 choose_lan() 改写，且单播目标正常收到上线包")
    finally:
        req = urllib.request.Request(
            f"http://127.0.0.1:{panel_port}/local/shutdown",
            data=b"{}",
            headers={"Content-Type": "application/json", "X-Xlt-Panel": "1", "Host": f"127.0.0.1:{panel_port}"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=3).read()
        except Exception:
            pass
        th.join(timeout=8)
        peer.close()
        daemon.choose_lan = orig_daemon_choose
        if orig_clock_check is not None:
            daemon.CLOCK_CHECK_S = orig_clock_check
        _signal.signal = orig_signal_fn  # type: ignore[assignment]


def main() -> int:
    fresh(WORK)
    test_discovery_eaddrnotavail_self_heal(WORK)
    test_daemon_startup_and_runtime_ip_change(WORK)
    test_explicit_bind_not_overwritten(WORK)
    print("全部通过")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Fail as exc:
        print("失败：", exc, file=sys.stderr)
        raise SystemExit(1)
