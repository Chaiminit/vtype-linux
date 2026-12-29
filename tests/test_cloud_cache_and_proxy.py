"""代理隧道、云响应缓存、离线/断网失败回放与退避逻辑测试（不访问外网）。"""
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'cloud'))
import 官方同步探针 as p
import 实时云桥接 as bridge


def make_cloud_request(seq=b'nihc', session=b'sess-1', req_no=1):
    body = p.blob(1, p.number(5, 1)) + b''.join(p.blob(3, bytes([c])) for c in seq) + p.number(11, 10) + p.number(12, 0)
    return p.number(1, 2) + p.blob(2, session) + p.blob(4, body) + p.number(5, req_no)


class _Resp:
    status = 200
    headers = {'Kb-CompressionType': '1'}

    def read(self, _limit):
        return b'ok'


class _TunnelConn:
    instances = []

    def __init__(self, host, port, timeout=None):
        self.host, self.port, self.timeout = host, port, timeout
        self.tunnel = None
        self.closed = False
        self.requests = []
        _TunnelConn.instances.append(self)

    def set_tunnel(self, host, port):
        self.tunnel = (host, port)

    def request(self, method, path, body, headers):
        self.requests.append((method, path))

    def getresponse(self):
        return _Resp()

    def close(self):
        self.closed = True


class ProbeProxyTest(unittest.TestCase):
    def setUp(self):
        _TunnelConn.instances = []

    def test_direct_when_no_proxy(self):
        probe = p.Probe.__new__(p.Probe)
        probe.proxy_url = ''
        conn = probe.open_connection()
        self.assertIsInstance(conn, __import__('http.client').client.HTTPSConnection)

    def test_proxy_tunnel_and_reuse(self):
        orig = p.http.client.HTTPSConnection
        p.http.client.HTTPSConnection = _TunnelConn
        try:
            probe = p.Probe.__new__(p.Probe)
            probe.proxy_url = ''
            probe.conn = None
            probe.set_proxy('http://127.0.0.1:7893')
            data, comp = probe.send('/api_v2', b'abc', {})
            self.assertEqual((data, comp), (b'ok', '1'))
            self.assertEqual(len(_TunnelConn.instances), 1)
            c = _TunnelConn.instances[0]
            self.assertEqual((c.host, c.port), ('127.0.0.1', 7893))
            self.assertEqual(c.tunnel, ('wetype.weixin.qq.com', 443))
            # 第二次请求复用同一条隧道连接
            probe.send('/api_v2', b'def', {})
            self.assertEqual(len(_TunnelConn.instances), 1)
            # 改代理时关闭旧连接
            probe.set_proxy('')
            self.assertTrue(c.closed)
        finally:
            p.http.client.HTTPSConnection = orig


class ResponseCacheTest(unittest.TestCase):
    def test_key_stable_across_sessions_and_lru_prune(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / 'c.db'
            cache = bridge.ResponseCache(db, p, ttl_seconds=3600, max_entries=2)
            try:
                k1 = cache.key_of(make_cloud_request(b'nihc', b's1', 1))
                self.assertEqual(k1, cache.key_of(make_cloud_request(b'nihc', b's2', 99)))
                self.assertNotEqual(k1, cache.key_of(make_cloud_request(b'wsmb', b's1', 1)))
                cache.put(k1, b'R1')
                self.assertEqual(cache.get(k1), b'R1')
                # 淘汰最久未使用项
                cache.prune()
                cache.db.execute('UPDATE cloud_cache SET used=? WHERE qkey=?', (time.time() - 10, k1))
                cache.db.commit()
                k2 = cache.key_of(make_cloud_request(b'wsmb'))
                k3 = cache.key_of(make_cloud_request(b'zgrm'))
                cache.put(k2, b'R2')
                cache.put(k3, b'R3')
                cache.prune()
                self.assertIsNone(cache.get(k1))
                self.assertEqual(cache.get(k3), b'R3')
                self.assertEqual(oct(os.stat(db).st_mode & 0o777), '0o600')
            finally:
                cache.close()

    def test_query_timeout_validation(self):
        self.assertEqual(bridge.query_timeout_seconds({}), 1.2)
        self.assertEqual(bridge.query_timeout_seconds({'query_timeout_seconds': 0.5}), 0.5)
        self.assertEqual(bridge.query_timeout_seconds({'query_timeout_seconds': True}), 1.2)
        self.assertEqual(bridge.query_timeout_seconds({'query_timeout_seconds': 99}), 1.2)


FAKE_CHILD = r'''
import os, socket, struct, sys
fd = int(os.environ['WETYPE_CLOUD_FD'])
s = socket.socket(fileno=fd)
print('READY', flush=True)
for line in sys.stdin:
    parts = line.strip().split()
    if not parts:
        continue
    if parts[0] == 'Q':
        break
    raw = bytes.fromhex(parts[1])
    task = int(parts[2])
    hdr = struct.pack('<5I', 0x57434c31, task, 4329, 2, len(raw))
    s.sendall(hdr + raw)
    pkt = s.recv(65536)
    magic, rtask, code, size = struct.unpack('<IIiI', pkt[:16])
    print(f'REPLY {rtask} {code} ' + pkt[16:16+size].hex(), flush=True)
s.close()
'''


class BridgeOfflineReplayTest(unittest.TestCase):
    def test_cache_served_when_cloud_unreachable(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            cache_db = d / 'cache.db'
            raw_req = make_cloud_request(b'nihc', b'sess1', 1)
            cached_body = b'\x08\x00\x1a\x00cached-response-payload'
            cache = bridge.ResponseCache(cache_db, p)
            qkey = cache.key_of(raw_req)
            cache.put(qkey, cached_body)
            cache.close()

            child_py = d / 'fake_child.py'
            child_py.write_text(FAKE_CHILD)
            cfg = {
                'enabled': True,
                'protocol_dir': str(ROOT / 'cloud'),
                'state_dir': str(d),
                'shim': __file__,   # 只需存在，fake_child 不会 dlopen
                'native_sync': False,
                # 127.0.0.1:9 未监听，回环 TCP 立即拒绝连接 -> 毫秒级模拟断网
                'proxy_url': 'http://127.0.0.1:9',
                'cloud_timeout_ms': 800,
                'cache_path': str(cache_db),
            }
            cfg_path = d / 'cfg.json'
            cfg_path.write_text(json.dumps(cfg))
            bridge_err = d / 'bridge.err'
            ef = open(bridge_err, 'w+', encoding='utf-8')
            proc = subprocess.Popen(
                [sys.executable, str(ROOT / 'cloud/实时云桥接.py'), '--config', str(cfg_path), '--', sys.executable, str(child_py)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=ef, text=True, bufsize=1,
            )
            try:
                self.assertEqual(proc.stdout.readline().strip(), 'READY')
                # 断网且命中缓存 -> code=0 且原样返回缓存字节
                proc.stdin.write(f'S {raw_req.hex()} 101\n')
                proc.stdin.flush()
                line = proc.stdout.readline().strip().split()
                self.assertEqual(line[:3], ['REPLY', '101', '0'])
                self.assertEqual(bytes.fromhex(line[3]), cached_body)
                # 退避期内另一个未缓存词 -> code=-2（回退本地候选），代理进程依然存活
                raw_miss = make_cloud_request(b'wsmb', b'sess1', 2)
                proc.stdin.write(f'S {raw_miss.hex()} 102\n')
                proc.stdin.flush()
                line2 = proc.stdout.readline().strip().split()
                self.assertEqual(line2[:3], ['REPLY', '102', '-2'])
                self.assertIsNone(proc.poll())
                proc.stdin.write('Q\n')
                proc.stdin.flush()
                proc.wait(timeout=5)
            except Exception:
                time.sleep(0.2)
                ef.flush(); ef.seek(0)
                raise AssertionError('bridge failed: ' + ef.read())
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=5)
                ef.close()
                proc.stdin.close()
                proc.stdout.close()


if __name__ == '__main__':
    unittest.main()
