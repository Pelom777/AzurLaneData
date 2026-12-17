"""从游戏 CDN 直接提取资源（立绘 / 图标 / 表情），输出到 public/。

为什么不用 AzurLaneExtractor：
    维护者已确认新版 azex 只出 json/lua、不做图片，旧源码已删除。
    但旧源码里的立绘合成逻辑（extract_painting.py）是有效的，这里按 UnityPy 1.25
    的 API 重新实现了一遍，只保留图片链路，去掉了 luajit / crid_mod / ffmpeg 依赖。

数据来源（实测可用，2026-10-20，CN 9.7.25）：
    1. 登录服 protobuf 握手拿版本号与各类 hash 列表的地址
    2. <cdn>/android/hash/<raw>           → path,size,md5 清单
    3. <cdn>/android/resource/<md5>       → AssetBundle 本体
    4. 依赖解析：AssetBundle 的 m_Dependencies 形如 cab-<md5(资源路径)>，
       所以只要手上有主清单，就能把依赖名反查回路径，不必打开每个包。

用法：
    python scripts/azl_assets.py --items painting --limit 3 --dry-run
    python scripts/azl_assets.py --items painting squareicon paintingface
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import socket
import struct
import sys
import time
import urllib.error
import urllib.request
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import (append_summary, die, is_asmr, is_censored,  # noqa: E402
                    is_n_variant, log, set_output, warn)

# --------------------------------------------------------------------------- 常量

SERVERS = {
    'CN': ('line1-login-bili-blhx.bilibiligame.net', 80, 'https://line3-patch-blhx.bilibiligame.net'),
    'EN': ('blhxusgate.yo-star.com', 80, 'https://blhxusstatic.akamaized.net'),
    'JP': ('blhxjploginapi.azurlane.jp', 80, 'https://blhxstatic.yo-star.com'),
    'KR': ('bl-kr-gate.xdg.com', 80, 'http://blcdn.imtxwy.com'),
    'TW': ('prod-all-login.azurlane.tw', 10080, 'http://blhxstatic.azurlane.tw'),
}

SEND_PAYLOAD = bytes.fromhex('000a002a300000082d120130')

# sc_10801 的字段表。未知字段一律跳过 —— 2026 的协议比 2023 多了字段 10，
# 旧代码在这里直接 KeyError。
FIELDS = {1: ('gateway_ip', 9), 2: ('gateway_port', 13), 3: ('url', 9),
          4: ('version', 9), 5: ('proxy_ip', 9), 6: ('proxy_port', 13),
          7: ('is_ts', 13), 8: ('timestamp', 13),
          9: ('monday_0oclock_timestamp', 13)}

# hash 清单后缀名 ↔ 版本号里的键名。2026 已扩展到 10 类，旧的 5 类照旧兼容。
HASH_KEYS = {
    'az': 'azhash', 'cv': 'cvhash', 'l2d': 'l2dhash', 'pic': 'pichash',
    'bgm': 'bgmhash', 'painting': 'paintinghash', 'manga': 'mangahash',
    'cipher': 'cipherhash', 'dorm': 'dormhash', 'map': 'maphash',
}

# 每个种类从哪份清单里找 bundle
CATEGORY_LIST = {
    'spine': 'az',
    'painting': 'painting',
    'paintingface': 'az',
    'squareicon': 'az',
    'shipicon': 'az',
    'shipyardicon': 'az',
    'equipicon': 'az',
    'qicon': 'az',
    'equips': 'az',
    'iconframe': 'az',
    'item': 'az',
    'bg': 'az',
    'skillicon': 'az',
    'herohrzicon': 'az',
}

# 站点目录名 ↔ 游戏清单里的资源前缀。
# 站点沿用早期命名，和游戏里的目录不总是一致，这里显式写死，别去猜。
#   public/shipicon/<name>.png    ← shipyardicon/<name>   （216x288，仓库旧快照是 192x256）
#   public/equipicon/<id>.png     ← equips/<id>
SOURCE_PREFIX = {
    'shipicon': 'shipyardicon',
    'equipicon': 'equips',
}

# 这些种类的产出名以 public/data 的引用集为准（见 load_used_names）。
# 仓库现有图标目录只收录站点真正用到的资源：shipicon 2157 个文件 100% 落在引用集内，
# 而游戏清单有 2671 个 —— 全量导出会多出几百个没人引用的文件。
USED_SCOPED = {'painting', 'squareicon', 'shipicon', 'equipicon', 'spine'}

# 不再作为独立类别导出的条目。
# `paintingface` 单独导出会写成扁平文件 paintingface/<name>_<i>.png，
# 而前端读的是子目录布局 paintingface/<name>/<i>.png（由 painting 导出时
# 经由 export_faces 产出）。两套布局各自导出过一次，2026-10-22 清掉了
# 13,799 个扁平文件 / 1.4 GB。留着这个护栏，避免有人手滑又跑一遍。
OBSOLETE_ITEMS = {'paintingface'}

# Spine 三件套（png + skel + atlas）没有独立目录前缀：包名以 `_skeletondata` 结尾，
# 散落在 spineitem/（12 个）、iconframe/（1 个）等处。
# 站点要的是「每个角色每个皮肤配套的小人」：游戏里在 `char/<皮肤名>`，
# 包里正好三件套（Texture2D + .skel + .atlas），共 3,281 个，与立绘数量同量级。
# 两个容易认错的邻居：
#   `spinepainting/<名>_res` 是动态皮肤（只有 224 套）
#   `shipmodels/<名>`        是战斗界面的 Q 版小头像（144×152，不是 spine）
SPINE_PREFIX = 'char/'

UA = {'User-Agent': 'Mozilla/5.0 (compatible; azl-assets/1.0)'}

# 当前资源包的 Unity 版本（实测 2022.3.62f3），用于少数没写版本号的包
FALLBACK_UNITY_VERSION = '2022.3.62f3'


# --------------------------------------------------------------------------- 版本

def _read_varint(buf: bytes, i: int):
    shift = result = 0
    while True:
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            return result, i


def _parse_proto(data: bytes) -> dict:
    out: dict = {}
    i, n = 0, len(data)
    while i < n:
        num, i = _read_varint(data, i)
        wtyp = num & 7
        num >>= 3
        if wtyp == 0:
            val, i = _read_varint(data, i)
        elif wtyp == 2:
            size, i = _read_varint(data, i)
            val = data[i:i + size]
            i += size
        elif wtyp == 1:
            val = data[i:i + 8]
            i += 8
        elif wtyp == 5:
            val = data[i:i + 4]
            i += 4
        else:
            raise ValueError(f'未知 wire type {wtyp}')
        if num not in FIELDS:
            continue
        name, typ = FIELDS[num]
        if typ == 9 and isinstance(val, bytes):
            val = val.decode('u8', 'replace')
        if num == 4:
            out.setdefault(name, []).append(val)
        else:
            out[name] = val
    return out


def get_version(server: str) -> dict:
    """登录服握手，返回 {'apk_url': ..., 'versions': {类型: {'version','raw'}}}"""
    host, port, _cdn = SERVERS[server]
    log(f'连接登录服 {host}:{port}')
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(15)
        s.connect((host, port))
        s.send(SEND_PAYLOAD)
        raw = s.recv(20480)
    if not raw:
        die('登录服没有返回数据')
    info = _parse_proto(raw[7:])
    result = {'apk_url': info.get('url', ''), 'versions': {}}
    for item in info.get('version', []):
        if not item.startswith('$'):
            continue
        parts = item.strip('$').split('$')
        key = parts[0]
        if key.endswith('hash'):
            key = key[:-4]
        ver = '.'.join((['0', '0', '0'] + parts[1:-1])[-3:])
        result['versions'][key] = {'version': ver, 'raw': item}
    return result


# --------------------------------------------------------------------------- HTTP

def http_get(url: str, retries: int = 3, timeout: int = 60,
             headers: dict | None = None) -> bytes:
    last = None
    hdrs = {**UA, **(headers or {})}
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            # 404 是确定性缺失（例如 9.8+ 已打包进底包 APK、未上传到热更 CDN 的资源），
            # 重试 3 次只会白白 sleep 6 秒，直接抛给上层走 APK Range 回退。
            if exc.code == 404:
                raise
            last = exc
            if attempt < retries:
                time.sleep(2 * attempt)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
            if attempt < retries:
                time.sleep(2 * attempt)
    raise RuntimeError(f'下载失败 {url}: {last}')


class ApkRangeReader:
    """按需通过 HTTP Range 从官方底包 APK 提取 assets/AssetBundles/<path>.ys。

    为什么需要它：
      2026-12-10 的 9.8.3 强更底包切换 Unity SBP 重编了全量资源，但热更 CDN
      不再托管「已内置在底包且未热更」的 ~3.8 万个 `.ys`（返回 404）。
      真实客户端直接读本地 APK；这里利用 pkg.biligame.com 支持 206 Partial Content
      且 `.ys` 在 ZIP 内为 STORED（未压缩）的特点：
        · 正常热更（CDN 200）完全不初始化、零请求；
        · 首次遇到 CDN 404 时，只拉一次 ZIP 中央目录（~4 MB）；
        · 之后每个 404 资源仅发 1 个小体积 Range 请求并校验 size 与 md5，无需下 2 GB 整包。
    """

    APK_UA = {'User-Agent': 'Dalvik/2.1.0 (Linux; U; Android 13; Pixel 7)'}

    def __init__(self, apk_url: str):
        self.apk_url = (apk_url or '').strip()
        self._total: int = 0
        self._entries: dict[str, tuple[int, int, int, int, int]] | None = None
        self._failed = False
        self.hits = 0

    def _range_get(self, start: int, end: int, timeout: int = 120) -> tuple[bytes, dict]:
        last = None
        hdrs = {**self.APK_UA, 'Range': f'bytes={start}-{end}'}
        for attempt in range(1, 4):
            try:
                req = urllib.request.Request(self.apk_url, headers=hdrs)
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return resp.read(), dict(resp.headers.items())
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last = exc
                if attempt < 3:
                    time.sleep(2 * attempt)
        raise RuntimeError(f'APK Range 请求失败 bytes={start}-{end}: {last}')

    def _load_index(self) -> bool:
        if self._entries is not None:
            return True
        if self._failed or not self.apk_url:
            return False
        try:
            # pkg.biligame.com 对 HEAD 返回 403，改用 GET bytes=0-0 取 Content-Range 总大小
            _, hdrs = self._range_get(0, 0, timeout=30)
            cr = next((v for k, v in hdrs.items() if k.lower() == 'content-range'), '')
            if '/' not in cr:
                raise RuntimeError(f'APK 不支持 Range（Content-Range={cr!r}）')
            total = int(cr.rsplit('/', 1)[1])
            self._total = total

            tail_len = min(65536, total)
            tail, _ = self._range_get(total - tail_len, total - 1, timeout=60)
            eocd = -1
            search_end = len(tail) - 18
            while search_end >= 4:
                cand = tail.rfind(b'PK\x05\x06', 0, search_end)
                if cand < 0:
                    break
                comment_len = struct.unpack_from('<H', tail, cand + 20)[0]
                if cand + 22 + comment_len == len(tail):
                    eocd = cand
                    break
                search_end = cand
            if eocd < 0:
                raise RuntimeError('APK 尾部未找到 ZIP EOCD')
            cd_size, cd_offset = struct.unpack_from('<II', tail, eocd + 12)
            # ZIP64 兼容（以防未来底包超过 4 GB）
            if cd_size == 0xFFFFFFFF or cd_offset == 0xFFFFFFFF:
                loc = tail.rfind(b'PK\x06\x07', 0, eocd)
                if loc < 0:
                    raise RuntimeError('APK 为 ZIP64 但缺少 EOCD64 Locator')
                z64_off = struct.unpack_from('<Q', tail, loc + 8)[0]
                z64, _ = self._range_get(z64_off, z64_off + 55, timeout=60)
                if not z64.startswith(b'PK\x06\x06'):
                    raise RuntimeError('ZIP64 EOCD 签名异常')
                cd_size, cd_offset = struct.unpack_from('<QQ', z64, 40)

            cd, _ = self._range_get(cd_offset, cd_offset + cd_size - 1, timeout=180)
            entries: dict[str, tuple[int, int, int, int, int]] = {}
            pos = 0
            limit = len(cd)
            while pos + 46 <= limit and cd[pos:pos + 4] == b'PK\x01\x02':
                method = struct.unpack_from('<H', cd, pos + 10)[0]
                comp_size, uncomp_size = struct.unpack_from('<II', cd, pos + 20)
                name_len, extra_len, comment_len = struct.unpack_from('<HHH', cd, pos + 28)
                local_off = struct.unpack_from('<I', cd, pos + 42)[0]
                name = cd[pos + 46:pos + 46 + name_len].decode('utf-8', 'replace')
                if extra_len and (uncomp_size == 0xFFFFFFFF or comp_size == 0xFFFFFFFF or local_off == 0xFFFFFFFF):
                    ex = cd[pos + 46 + name_len:pos + 46 + name_len + extra_len]
                    ep = 0
                    while ep + 4 <= len(ex):
                        eid, esz = struct.unpack_from('<HH', ex, ep)
                        ep += 4
                        if eid == 0x0001:
                            fp = ep
                            if uncomp_size == 0xFFFFFFFF and fp + 8 <= ep + esz:
                                uncomp_size = struct.unpack_from('<Q', ex, fp)[0]; fp += 8
                            if comp_size == 0xFFFFFFFF and fp + 8 <= ep + esz:
                                comp_size = struct.unpack_from('<Q', ex, fp)[0]; fp += 8
                            if local_off == 0xFFFFFFFF and fp + 8 <= ep + esz:
                                local_off = struct.unpack_from('<Q', ex, fp)[0]; fp += 8
                            break
                        ep += esz
                entries[name] = (method, comp_size, uncomp_size, local_off, name_len)
                pos += 46 + name_len + extra_len + comment_len
            self._entries = entries
            log(f'已加载底包 APK 索引（{len(entries)} 项，{total / 1048576:.1f} MB），用于 CDN 404 按需回退')
            return True
        except Exception as exc:
            self._failed = True
            warn(f'底包 APK 索引加载失败，无法回退 404 资源: {exc}')
            return False

    def extract(self, rel_path: str, expect_md5: str | None = None,
                expect_size: int | None = None) -> bytes | None:
        if not self._load_index() or self._entries is None:
            return None
        info = None
        for cand in (f'assets/AssetBundles/{rel_path}.ys', f'assets/AssetBundles/{rel_path}'):
            info = self._entries.get(cand)
            if info is not None:
                break
        if info is None:
            return None
        method, comp_size, uncomp_size, local_off, name_len = info
        if expect_size and uncomp_size != expect_size:
            return None
        # 一次 Range 同时拿下 local header（30 + name_len + extra）和主体数据
        end = min(self._total - 1, local_off + 30 + name_len + 256 + comp_size - 1)
        raw, _ = self._range_get(local_off, end)
        if len(raw) < 30 or raw[:4] != b'PK\x03\x04':
            raise RuntimeError(f'APK ZIP 本地头异常: {rel_path}')
        l_name_len, l_extra_len = struct.unpack_from('<HH', raw, 26)
        data_start = 30 + l_name_len + l_extra_len
        if len(raw) < data_start + comp_size:
            payload, _ = self._range_get(local_off + data_start,
                                         local_off + data_start + comp_size - 1)
        else:
            payload = raw[data_start:data_start + comp_size]
        if method == 0:
            blob = payload
        elif method == 8:
            blob = zlib.decompress(payload, -15)
        else:
            raise RuntimeError(f'APK 不支持的压缩方式 {method}: {rel_path}')
        if expect_size and len(blob) != expect_size:
            raise RuntimeError(f'APK 大小不符 {rel_path}: 期望 {expect_size} 实际 {len(blob)}')
        if expect_md5:
            actual = hashlib.md5(blob).hexdigest()
            if actual != expect_md5:
                raise RuntimeError(f'APK MD5 不符 {rel_path}: 期望 {expect_md5} 实际 {actual}')
        self.hits += 1
        return blob


def fetch_hash_list(cdn: str, raw: str) -> dict:
    """path -> {'size','md5'}"""
    data = http_get(f'{cdn}/android/hash/{raw}', timeout=120)
    res = {}
    for line in data.decode('u8', 'replace').splitlines():
        if not line:
            continue
        try:
            path, size, md5 = line.split(',')
        except ValueError:
            continue
        res[path] = {'size': int(size), 'md5': md5}
    return res


def download_bundle(cdn: str, md5: str, dest: Path, expect_size: int | None = None,
                    *, rel_path: str | None = None,
                    apk_reader: ApkRangeReader | None = None):
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + '.part')
    url = f'{cdn}/android/resource/{md5}'
    try:
        blob = http_get(url, timeout=180)
    except urllib.error.HTTPError as exc:
        if exc.code == 404 and apk_reader is not None and rel_path:
            blob = apk_reader.extract(rel_path, expect_md5=md5, expect_size=expect_size)
            if blob is not None:
                tmp.write_bytes(blob)
                tmp.replace(dest)
                return
        raise RuntimeError(f'下载失败 {url}: {exc}') from exc
    tmp.write_bytes(blob)
    if expect_size and tmp.stat().st_size != expect_size:
        tmp.unlink()
        raise RuntimeError(f'大小不符 {dest.name}: 期望 {expect_size}')
    tmp.replace(dest)


def load_dependencies_manifest(az_list: dict, cdn: str, cache: Path,
                               apk_reader: ApkRangeReader | None = None) -> dict[str, list[str]]:
    """加载官方 dependencies 包（SBP CompatibilityAssetBundleManifest）。

    9.8+ 切换到 Unity ScriptableBuildPipeline 后，bundle 内部 CAB 名不再等于
    md5(资源路径)，旧的 path_map 反查全部失效。`dependencies` 就在 az 清单里（约 6.7 MB），
    内含全量 bundle -> [依赖 bundle 路径] 映射，直接解析它即可准确拿到所有 _tex 依赖。
    """
    info = az_list.get('dependencies')
    if not info:
        return {}
    bundle = cache / 'dependencies'
    if not bundle.exists():
        download_bundle(cdn, info['md5'], bundle, info['size'],
                        rel_path='dependencies', apk_reader=apk_reader)
    import UnityPy
    env = UnityPy.load(str(bundle))
    dep_map: dict[str, list[str]] = {}
    for obj in env.objects:
        if obj.type.name == 'MonoBehaviour':
            try:
                tt = obj.read_typetree()
            except Exception:
                continue
            keys = tt.get('m_Keys')
            vals = tt.get('m_Values')
            if isinstance(keys, list) and isinstance(vals, list) and len(keys) == len(vals):
                for k, v in zip(keys, vals):
                    deps = v.get('m_Dependencies') if isinstance(v, dict) else None
                    if isinstance(k, str) and deps:
                        dep_map[k.lower()] = [d.lower() for d in deps if isinstance(d, str)]
                break
        elif obj.type.name == 'AssetBundleManifest':
            try:
                tt = obj.read_typetree()
            except Exception:
                continue
            names = {idx: name for idx, name in (tt.get('AssetBundleNames') or [])}
            for idx, entry in (tt.get('AssetBundleInfos') or []):
                name = names.get(idx)
                deps = (entry or {}).get('AssetBundleDependencies') or []
                if isinstance(name, str) and deps:
                    dep_map[name.lower()] = [d.lower() for d in deps if isinstance(d, str)]
            if dep_map:
                break
    log(f'加载依赖清单 dependencies: {len(dep_map)} 条')
    return dep_map


# --------------------------------------------------------------------------- 图像工具

def _np():
    import numpy as np
    return np


def to_bgra(texture):
    import cv2 as cv
    import numpy as np
    img = np.array(texture.image.convert('RGBA'))
    return cv.cvtColor(img, cv.COLOR_RGBA2BGRA)


def decode_mesh(tt: dict):
    """Unity 2022 的 Mesh 用 m_VertexData + m_Channels 描述顶点流。

    只处理 format=0(float32) 的未压缩单流 —— 立绘正是这种。压缩流(m_CompressedMesh)
    交给 UnityPy 的 helper 也不划算，直接跳过该图层即可。
    """
    np = _np()
    vd = tt.get('m_VertexData') or {}
    count = vd.get('m_VertexCount') or 0
    raw = bytes(vd.get('m_DataSize') or b'')
    channels = vd.get('m_Channels') or []
    if not count or not raw or len(channels) < 5:
        return None
    stride = 0
    for ch in channels:
        if ch.get('dimension'):
            stride = max(stride, ch['offset'] + ch['dimension'] * 4)
    if stride <= 0 or len(raw) < count * stride:
        return None
    pos_ch, uv_ch = channels[0], channels[4]
    vertices = np.zeros((count, 2))
    uvs = np.zeros((count, 2))
    for i in range(count):
        base = i * stride
        vertices[i] = np.frombuffer(raw, '<f4', 3, base + pos_ch['offset'])[:2]
        uvs[i] = np.frombuffer(raw, '<f4', 2, base + uv_ch['offset'])
    dtype = '<u2' if tt.get('m_IndexFormat', 0) == 0 else '<u4'
    indices = np.frombuffer(bytes(tt['m_IndexBuffer']), dtype=dtype)
    total = sum(sb['indexCount'] // 3 for sb in tt.get('m_SubMeshes') or [])
    if total <= 0 or len(indices) < total * 3:
        return None
    return vertices, uvs, indices[: total * 3].reshape(total, 3)


def render_mesh_layer(atlas, mesh_tt):
    """按 Mesh 的三角形把图集还原成独立图层，返回 (图, 图层在原始 sprite 里的包围盒)"""
    import cv2 as cv
    np = _np()
    decoded = decode_mesh(mesh_tt)
    if decoded is None:
        return None, None
    verts, uvs, tris = decoded

    def box_of(points):
        return np.array([points.min(0), points.max(0)])

    vbox = box_of(verts)
    vertex = np.round(verts - vbox[0]).astype('int')
    w, h = np.round(vbox[1] - vbox[0]).astype('int')
    if w <= 0 or h <= 0:
        return None, None
    hi_img, wi_img = atlas.shape[:2]
    uv = np.floor(uvs * np.array([wi_img, hi_img]) + 0.5).astype('int')

    canvas = np.zeros((h, w, 4), dtype='uint8')
    flipped = cv.flip(atlas, 0)
    for tri in tris:
        sb = box_of(uv[tri])
        db = box_of(vertex[tri])
        if np.any(db[0] >= (w, h)):
            continue
        db[1] = np.minimum(db[1], (w, h))
        if np.any(db[1] <= db[0]):
            continue
        sb[1] = sb[0] + (db[1] - db[0])
        x0, y0 = int(db[0][0]), int(db[0][1])
        x1, y1 = int(db[1][0]), int(db[1][1])
        sx0, sy0 = int(sb[0][0]), int(sb[0][1])
        sx1, sy1 = int(sb[1][0]), int(sb[1][1])
        piece = flipped[sy0:sy1, sx0:sx1]
        if piece.size == 0:
            continue
        if piece.shape[:2] != (y1 - y0, x1 - x0):
            piece = cv.resize(piece, (x1 - x0, y1 - y0), interpolation=cv.INTER_LINEAR)
        canvas[y0:y1, x0:x1] = piece
    return cv.flip(canvas, 0), vbox


def paste(dst, src, x, y):
    """带 alpha 的叠加（对齐 extract_painting.paste_image 的语义）"""
    import numpy as np
    h1, w1 = dst.shape[:2]
    h2, w2 = src.shape[:2]
    x, y = int(max(0, x)), int(max(0, y))
    if x >= w1 or y >= h1:
        return dst
    w2 = min(w2, w1 - x)
    h2 = min(h2, h1 - y)
    if w2 <= 0 or h2 <= 0:
        return dst
    src = src[:h2, :w2]
    region = dst[y:y + h2, x:x + w2]
    a1 = src[:, :, 3:4].astype(np.float32) / 255
    a2 = region[:, :, 3:4].astype(np.float32) / 255
    a = a1 + a2 * (1 - a1)
    safe = np.where(a == 0, 1, a)
    rgb = (src[:, :, :3] * a1 + region[:, :, :3] * a2 * (1 - a1)) / safe
    dst[y:y + h2, x:x + w2, :3] = np.clip(rgb, 0, 255).astype(np.uint8)
    dst[y:y + h2, x:x + w2, 3:4] = np.clip(a * 255, 0, 255).astype(np.uint8)
    return dst


# --------------------------------------------------------------------------- 立绘

class PaintingMerger:
    """把一个立绘的布局包 + 依赖贴图合成一张完整立绘"""

    def __init__(self, layout: Path, workdir: Path, path_map: dict, cdn: str,
                 dep_paths: list[str] | None = None):
        import UnityPy
        self.workdir = workdir
        self.path_map = path_map      # md5(资源路径) -> 资源路径（旧版 9.7 兜底）
        self.dep_paths = dep_paths or []  # 官方 dependencies 清单给出的依赖路径（9.8+ SBP）
        self.cdn = cdn
        self.env = UnityPy.load(str(layout))
        self.unitypy = UnityPy
        self._index()
        self.layout_file = next(iter(self.env.objects)).assets_file
        self._load_deps()

    def _index(self):
        from UnityPy.files.SerializedFile import SerializedFile
        self.cab = {}
        for f in self.env.files.values():
            if isinstance(f, SerializedFile):
                self.cab[f.name.lower()] = f
            for k, v in getattr(f, 'files', {}).items():
                if isinstance(v, SerializedFile):
                    self.cab[k.lower()] = v

    def _load_deps(self):
        loaded: set[str] = set()
        for rel in self.dep_paths:
            if rel in loaded:
                continue
            cand = self.workdir / rel
            if not cand.exists():
                continue
            self.env.load([str(cand)])
            loaded.add(rel)
        for ext in self.layout_file.externals:
            cab = ext.name
            if not cab.lower().startswith('cab-'):
                continue
            rel = self.path_map.get(cab[4:].lower())
            if not rel or rel in loaded:
                continue
            cand = self.workdir / rel
            if not cand.exists():
                continue
            self.env.load([str(cand)])
            loaded.add(rel)
        self._index()

    def _reader(self, pptr):
        if not pptr or not pptr.get('m_PathID'):
            return None
        fid = pptr.get('m_FileID', 0)
        sf = self.layout_file if fid == 0 else self.cab.get(self.layout_file.externals[fid - 1].name.lower())
        if sf is None:
            return None
        return sf.objects.get(pptr['m_PathID'])

    def _stack(self, trans, prev):
        np = _np()

        def pt(p):
            if hasattr(p, 'X'):
                return np.array([p.X, p.Y], dtype='float64')
            if hasattr(p, 'x'):
                return np.array([p.x, p.y], dtype='float64')
            return np.array(p, dtype='float64')

        size = pt(trans.m_SizeDelta)
        if prev is None:
            target = cur = size / 2
        else:
            target = cur = prev[0]
            base_scale = prev[1]
        anchor = pt(trans.m_AnchoredPosition)
        anchor[1] *= -1
        pivot = pt(trans.m_Pivot)
        pivot[1] = 1 - pivot[1]
        pivot_pos = size * pivot
        pivot_target = target + anchor
        pos = pivot_target - pivot_pos
        if prev is None:
            pos = np.array([0.0, 0.0])
            scale = np.array([1.0, 1.0])
            box = np.array([pos, pos + size])
        else:
            scale = base_scale * pt(trans.m_LocalScale)
            box = np.array([pos, pos + size])
            if np.any(scale != 1):
                box = (box - pivot_target) * scale + pivot_target
        return box, (target, scale)

    def collect(self):
        roots = []
        for o in self.env.objects:
            if o.type.name != 'RectTransform':
                continue
            d = o.read()
            if getattr(d.m_Father, 'path_id', 0) == 0:
                roots.append(d)
        if len(roots) != 1:
            raise ValueError(f'根节点数量异常: {len(roots)}')
        self.layers = []
        self.face_box = None
        self._walk(roots[0], None)
        return self.layers

    def _walk(self, trans, prev):
        np = _np()
        go = trans.m_GameObject.read()
        name = go.m_Name
        if name in ('frameContain', 'Touch'):
            return
        if trans.object_reader.type.name != 'RectTransform':
            return
        box, cur = self._stack(trans, prev)
        if name == 'face':
            if self.face_box is None:
                self.face_box = box
            return
        layer = None
        for comp in go.m_Component:
            cobj = comp.component if hasattr(comp, 'component') else comp.get_obj()
            if cobj.type.name != 'MonoBehaviour':
                continue
            try:
                tt = cobj.read_typetree()
            except Exception:
                continue
            if 'm_Sprite' in tt:
                layer = self._load_layer(tt, box)
                break
        if layer is not None:
            self.layers.append({'name': name, **layer})
        for child in trans.m_Children:
            self._walk(child.read(), cur)

    def _load_layer(self, mono, box):
        np = _np()
        reader = self._reader(mono.get('m_Sprite'))
        if reader is None:
            return None
        sprite = reader.read()
        tex_pptr = getattr(sprite.m_RD, 'texture', None)
        if tex_pptr is None:
            return None
        atlas = to_bgra(tex_pptr.read())
        raw = mono.get('mRawSpriteSize') or {}
        size = np.array([float(raw.get('x') or 0), float(raw.get('y') or 0)])
        mesh_reader = self._reader(mono.get('mMesh'))
        if mesh_reader is None:
            return {'img': atlas, 'box': box}
        img, vbox = render_mesh_layer(atlas, mesh_reader.read_typetree())
        if img is None:
            return None
        # 图层在图集里的位置 → UI 坐标
        if size[0] <= 0 or size[1] <= 0:
            return None
        h = size[1]
        vb = np.array([vbox[0], vbox[1]], dtype='float64')
        vb[0, 1], vb[1, 1] = h - vbox[1, 1], h - vbox[0, 1]
        scale = (box[1] - box[0]) / size
        realbox = vb * scale + box[0]
        if np.max(np.abs(realbox)) > 20000:
            return None
        return {'img': img, 'box': realbox}

    def compose(self):
        np = _np()
        import cv2 as cv
        layers = [l for l in self.layers if l['img'] is not None and l['img'].size > 0]
        if not layers:
            return None
        boxes = np.array([l['box'] for l in layers], dtype='float64')
        offset = boxes[:, 0].min(0)
        box_sizes = boxes[:, 1] - boxes[:, 0]
        img_sizes = np.array([[l['img'].shape[1], l['img'].shape[0]] for l in layers], dtype='float64')
        with np.errstate(divide='ignore', invalid='ignore'):
            scales = np.where(img_sizes > 0, box_sizes / img_sizes, np.inf)
        rescale = np.min(scales)
        if not np.isfinite(rescale) or rescale <= 0:
            rescale = 1.0
        boxes = np.round((boxes - offset) / rescale).astype('int')
        w, h = boxes[:, 1].max(0)
        if w <= 0 or h <= 0:
            return None
        canvas = np.zeros((int(h), int(w), 4), dtype='uint8')
        for layer, bx in zip(layers, boxes):
            target = (int(bx[1][0] - bx[0][0]), int(bx[1][1] - bx[0][1]))
            img = layer['img']
            if target[0] <= 0 or target[1] <= 0:
                continue
            if (img.shape[1], img.shape[0]) != target:
                img = cv.resize(img, target, interpolation=cv.INTER_LINEAR)
            canvas = paste(canvas, img, bx[0][0], bx[0][1])
        # 低分辨率图层说明解析到了占位资源，不值得写出去
        if min(canvas.shape[:2]) < 200:
            return None
        return canvas


# --------------------------------------------------------------------------- 导出


def load_used_names(data_dir: Path) -> set[str]:
    """从 public/data 里收集站点真正引用的资源名。

    站点所有图片都用 `${cdn}/<目录>/${painting}.png` 拼路径，
    所以 data 里每个 `painting` 字段（含嵌套）就是一份必需的资源名清单。
    实测：这份清单覆盖仓库 shipicon 全部 2157 个文件（0 漏），
    仅比仓库多 7 个 NPC 图标（仓库额外收录的，我们只增不删，不受影响）。
    """
    used: set[str] = set()

    def walk(node):
        if isinstance(node, dict):
            for key, val in node.items():
                if key == 'painting' and isinstance(val, str):
                    used.add(val.lower())
                else:
                    walk(val)
        elif isinstance(node, list):
            for val in node:
                walk(val)

    if not data_dir.is_dir():
        return used
    for path in sorted(data_dir.glob('*.json')):
        raw = path.read_text('utf-8').strip()
        if not raw:            # 仓库里有几个 0 字节的占位文件
            continue
        try:
            walk(json.loads(raw))
        except Exception as exc:
            warn(f'{path.name} 解析失败，跳过引用集统计: {exc}')
    return used


def export_texture_bundle(bundle: Path, dest_dir: Path,
                          base_name: str) -> list[Path] | None:
    """贴图类资源 → `<dir>/<资源名>.png`。

    站点是按 `${cdn}/<目录>/${painting}.png` 直接拼路径取图的，
    所以文件名必须是资源名的全小写形式；只有包里含多张贴图时才接贴图名。

    返回 `None` 表示**包里根本没有 Texture2D**（纯 prefab 包，如
    `iconframe/10003`）—— 调用方应当跳过并记入 state，而不是算失败：
    否则每轮都会重试它、每轮都报「失败 1」。
    返回空列表才表示「有贴图但一张也没导出来」，那才是真失败。
    """
    import UnityPy
    from painting_site import save_png
    env = UnityPy.load(str(bundle))
    textures = []
    for obj in env.objects:
        if obj.type.name != 'Texture2D':
            continue
        try:
            textures.append(obj.read())
        except Exception as exc:
            warn(f'{bundle.name} 贴图读取失败: {exc}')
    if not textures:
        return None
    written: list[Path] = []
    for data in textures:
        tex_name = (getattr(data, 'm_Name', '') or '').strip()
        name = base_name if len(textures) == 1 else (
            f'{base_name}_{tex_name}' if tex_name else base_name)
        try:
            written.append(save_png(dest_dir / f'{name}.png', to_bgra(data)))
        except Exception as exc:
            warn(f'{bundle.name} 贴图导出失败: {exc}')
    return written


def _extract_spine_text_ext(m_name: str) -> str:
    raw = (m_name or '').strip()
    low = raw.lower()
    if low.endswith('.txt'):
        raw = raw[:-4]
    elif low.endswith('.bytes'):
        raw = raw[:-6]
    return Path(raw).suffix.lower()


def _collect_spine_from_dep(dep_bundle: Path, name: str, texs: list,
                            texts: dict[str, object]) -> None:
    """从依赖包中补齐被 SBP 去重拆走的 spine 资源。

    仅提取容器路径位于 `assets/artresource/char/<name>/` 下的资产，避免像
    `painting/quejie_tex` 这样同时打包了立绘图集与小人贴图时误取立绘图集。
    """
    import UnityPy
    dep_env = UnityPy.load(str(dep_bundle))
    prefix = f'assets/artresource/char/{name.lower()}/'
    containers: dict[int, str] = {}
    for obj in dep_env.objects:
        if obj.type.name == 'AssetBundle':
            try:
                ab = obj.read()
                raw_c = getattr(ab, 'm_Container', None) or []
                pairs = raw_c.items() if isinstance(raw_c, dict) else raw_c
                for cpath, info in pairs:
                    pid = getattr(getattr(info, 'asset', None), 'path_id', 0)
                    if pid and isinstance(cpath, str):
                        containers[pid] = cpath.lower()
            except Exception:
                pass
    need_tex = not texs
    for obj in dep_env.objects:
        cpath = containers.get(obj.path_id) or (getattr(obj, 'container', None) or '').lower()
        if not cpath.startswith(prefix):
            continue
        kind = obj.type.name
        if kind == 'Texture2D' and need_tex:
            texs.append(obj.read())
        elif kind == 'TextAsset':
            data = obj.read()
            ext = _extract_spine_text_ext(getattr(data, 'm_Name', '') or '')
            if ext in ('.skel', '.atlas') and ext not in texts:
                texts[ext] = data


def export_spine_bundle(bundle: Path, out_root: Path,
                        name: str,
                        dep_files: list[Path] | None = None,
                        quiet_missing: bool = False) -> tuple[str, list[Path]] | None:
    """Spine 小人包 → `spine/<name>/{<页>.png..., <name>.skel, <name>.atlas}`。

    游戏里每船一套的小人在 `char/<皮肤名>`，包里通常是若干 Texture2D
    + 两个 TextAsset（`.skel` 二进制、`.atlas` 文本）。
    9.8+ SBP 去重会把极少数共用资产拆到依赖包（如 `char/quejie` 的贴图在
    `painting/quejie_tex`，`char/yalisangna_alter` 的三件套在
    `spinepainting/yalisangna_alter_res`），此时通过 `dep_files` 按容器路径补齐。

    命名规则：
      · 目录名与 skel/atlas 名用包名（就是站点认的皮肤名）；
      · png 用**各自的贴图名**——多页图集里 atlas 正文写的页名就是它
        （`feiteliedadi_5.png` / `feiteliedadi_52.png` …），改了就对不上。
      · TextAsset 名剥掉 `.txt` / `.bytes`（Unity 存的是导出工具的原始文件名）。
    """
    import UnityPy
    from painting_site import save_png

    env = UnityPy.load(str(bundle))
    texs = []
    texts: dict[str, object] = {}
    for obj in env.objects:
        kind = obj.type.name
        if kind == 'Texture2D':
            texs.append(obj.read())
        elif kind == 'TextAsset':
            data = obj.read()
            ext = _extract_spine_text_ext(getattr(data, 'm_Name', '') or '')
            if ext in ('.skel', '.atlas'):
                texts[ext] = data

    if (not texs or len(texts) < 2) and dep_files:
        for dep in dep_files:
            if dep.exists():
                _collect_spine_from_dep(dep, name, texs, texts)

    if not texs or len(texts) < 2:
        if not quiet_missing:
            warn(f'{bundle.name}: 不是 spine 三件套'
                 f'（贴图 {len(texs)} 张，TextAsset {sorted(texts)}），跳过')
        return None

    out_dir = out_root / name
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for tex in texs:
        page = (getattr(tex, 'm_Name', '') or '').strip() or name
        written.append(save_png(out_dir / f'{page}.png', to_bgra(tex)))
    for ext, data in texts.items():
        raw = data.m_Script
        blob = (raw.encode('utf-8', 'surrogateescape')
                if isinstance(raw, str) else bytes(raw))
        target = out_dir / f'{name}{ext}'
        target.write_bytes(blob)
        written.append(target)
    return name, written


def export_painting(bundle: Path, cache: Path, path_map: dict, cdn: str,
                    public: Path, name: str, face_bundle: Path | None = None,
                    out_dir: str | None = None,
                    dep_paths: list[str] | None = None) -> dict:
    """立绘 → public/painting/<name>/{json, png, obj}（格式与站点仓库逐项对齐）。

    `<name>_ex` 是改造版（同人改造/换装），游戏里是**独立资源包**，包内基底层
    叫 `<name>_ex`。产物写进本体目录（`out_dir` 给本体名），json 名仍是
    `<name>_ex.json`；但 json 里的基底层 key 必须写成本体名 —— 前端取基底
    尺寸与枢轴用的是 `json[name]`，name 是本体重绘名。

    为什么敢写进本体目录：`_ex` 包的 externals 直接指向本体的 `<name>_tex`
    （8 个变体全部如此，见 docs/CDN.md §4.9），它没有自己的基底贴图，
    所以基底层写出来的字节与本体的完全一致，覆盖是空操作。下面留了一道
    兜底：万一下次真不一致，还原本体文件并告警，而不是静默改掉本体。
    """
    import painting_site as P
    merger = PaintingMerger(bundle, cache, path_map, cdn, dep_paths=dep_paths)
    base_key = name[:-3] if name.endswith('_ex') else name
    exporter = P.PaintingExporter(merger, name, base_key)
    exporter.collect()

    faces: list[Path] = []
    face_size = None
    if face_bundle is not None:
        faces = P.export_faces(face_bundle, public / 'paintingface' / name)
        if faces:
            import cv2 as cv
            first = cv.imread(str(faces[0]), cv.IMREAD_UNCHANGED)
            if first is not None:
                face_size = [float(first.shape[1]), float(first.shape[0])]

    dest = public / 'painting' / (out_dir or name)
    guard = None
    if out_dir and out_dir != name:
        shared = dest / f'{base_key}.png'
        if shared.exists():
            guard = (shared, shared.read_bytes())

    info = exporter.export(dest, faces, face_size)

    if guard is not None:
        shared, old_bytes = guard
        if shared.read_bytes() != old_bytes:
            shared.write_bytes(old_bytes)
            warn(f'{name}: 基底层与本体重名但内容不同，已还原本体文件 —— '
                 f'这个 _ex 得改用独立目录')
            info['skipped'].append(f'{base_key}(基底贴图与本体不一致)')
            info['files'] = [f for f in info['files'] if f != shared]

    info['files'] = list(info['files']) + faces
    return info


# --------------------------------------------------------------------------- 主流程

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--server', default='CN')
    ap.add_argument('--public', default='public')
    ap.add_argument('--cache', default='.azl/bundles',
                    help='bundle 缓存目录，放在 runner 缓存里可显著加速')
    ap.add_argument('--state', default='.azl/assets-state.json')
    ap.add_argument('--items', nargs='*', default=None,
                    help='要处理的资源类别，默认 painting + 两种图标')
    ap.add_argument('--limit', type=int, default=0, help='每类最多处理几个（调试用）')
    ap.add_argument('--only', default='',
                    help='只处理这些名字（逗号分隔，不带目录前缀）。'
                         '配合 --force 用来单独重跑某个资源，避免全量重传')
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--force', action='store_true', help='忽略增量状态，全部重跑')
    ap.add_argument('--report-files', default='',
                    help='把本次写出的文件写成 NUL 分隔清单，供 commit.py --paths-from 使用')
    ap.add_argument('--report-failures', default='',
                    help='把失败资源的名单写成 json（path / item / size / reason）。'
                         '只报 failed=N 是没法排查的：日志滚过去就找不到了，'
                         '而失败项不写 state，下一轮会自己重试，'
                         '真正需要的是"这一轮到底哪几个没过"')
    ap.add_argument('--no-face', action='store_true', help='不导出表情')
    ap.add_argument('--seed', action='store_true',
                    help='状态播种：目标文件已存在就视为已同步，并把当前 md5 记进 state。'
                         '状态文件丢失/换了仓库（CI 缓存不跨仓库）时用，'
                         '否则会把已入库的几十 GB 资源重新下一遍')
    ap.add_argument('--scope', choices=('used', 'all'), default='used',
                    help='used=只导 public/data 引用到的资源（与仓库收录规则一致）；'
                         'all=清单里的全导')
    ap.add_argument('--shard', default='', metavar='I/N',
                    help='分片：只处理 crc32(名字) %% N == I 的那一份（I 从 0 起）。'
                         '给磁盘紧张的环境分批全量重建用；按名字取模而不是按顺序切，'
                         '所以分片结果与清单顺序无关，重跑时同一批还是同一批')
    ap.add_argument('--plan', action='store_true',
                    help='只盘点不生成：走与正式运行**完全相同**的枚举与过滤，'
                         '数出 state 里已过期/缺失的资源量，写到 $GITHUB_OUTPUT。'
                         '用来决定该分几片，而不是让人提前猜')
    args = ap.parse_args()

    shard_i, shard_n = 0, 1
    if args.shard:
        try:
            _i, _n = args.shard.split('/')
            shard_i, shard_n = int(_i), int(_n)
        except ValueError:
            die(f'--shard 需要 I/N 形式，收到 {args.shard!r}')
        if not 0 <= shard_i < shard_n:
            die(f'--shard 越界: {args.shard}（要求 0 <= I < N）')

    # 盘点模式不碰解码，也就不需要 UnityPy / cv2 —— 这让 CI 的 prep job
    # 可以完全不装依赖（省掉约 40 秒的 pip install）。
    if not args.plan:
        import UnityPy
        import cv2  # noqa: F401  提前失败，避免下完几十 GB 才发现缺依赖
        UnityPy.config.FALLBACK_UNITY_VERSION = FALLBACK_UNITY_VERSION

    server = args.server.upper()
    if server not in SERVERS:
        die(f'未知服务器 {server}')
    _host, _port, cdn = SERVERS[server]
    public = Path(args.public)
    cache = Path(args.cache)
    cache.mkdir(parents=True, exist_ok=True)

    version = get_version(server)
    apk = version['apk_url']
    apk_reader = ApkRangeReader(apk) if apk and not args.plan else None
    dep_manifest: dict[str, list[str]] | None = None
    log(f'版本 {server}: ' + ', '.join(f'{k}={v["version"]}' for k, v in version['versions'].items()))

    lists: dict[str, dict] = {}

    def get_list(kind: str) -> dict:
        if kind not in lists:
            info = version['versions'].get(kind)
            if not info:
                warn(f'服务器没有 {kind} 的版本信息，跳过')
                return {}
            log(f'拉取 {kind} 清单 ...')
            lists[kind] = fetch_hash_list(cdn, info['raw'])
            log(f'  {len(lists[kind])} 条')
        return lists[kind]

    state = {}
    if Path(args.state).exists() and not args.force:
        try:
            state = json.loads(Path(args.state).read_text('u8'))
        except json.JSONDecodeError:
            warn('状态文件损坏，按全量处理')
    state.setdefault('version', {})[server] = {
        k: v['version'] for k, v in version['versions'].items()}
    prev = state.setdefault('items', {}).setdefault(server, {})

    report = {'new': 0, 'changed': 0, 'skipped': 0, 'seeded': 0, 'failed': 0,
              'files': 0, 'unused': 0, 'other_shard': 0, 'no_texture': 0,
              'censored': 0, 'n_variant': 0, 'asmr': 0,
              'pending': 0, 'pending_bytes': 0}
    failures: list[dict] = []
    written: list[Path] = []
    items = args.items or ['painting', 'squareicon', 'shipicon']
    if shard_n > 1:
        log(f'分片 {shard_i}/{shard_n}：只处理 crc32(名字) % {shard_n} == {shard_i} 的部分')

    used = set()
    if args.scope == 'used':
        used = load_used_names(public / 'data')
        if used:
            log(f'引用集: public/data 里 {len(used)} 个 painting 名')
        else:
            warn('public/data 不可用，回退为全量导出（--scope all）')

    for item in items:
        if item in OBSOLETE_ITEMS:
            warn(f'{item} 不再作为独立类别导出（表情由 painting 顺带产出），已跳过')
            continue
        mapping = get_list(CATEGORY_LIST.get(item, 'az'))
        if not mapping:
            continue
        if item == 'spine':
            prefix = SPINE_PREFIX
            targets = {p: v for p, v in mapping.items()
                       if p.startswith(SPINE_PREFIX)}
        else:
            prefix = SOURCE_PREFIX.get(item, item)
            targets = {p: v for p, v in mapping.items() if p.startswith(prefix + '/')}
        if args.only:
            allow = {n.strip().lower() for n in args.only.split(',') if n.strip()}
            targets = {p: v for p, v in targets.items()
                       if p.split('/', 1)[1].lower() in allow}
        # 判断 `_ex` 变体是否成立：<name>_ex 的 `<name>` 必须本身是个立绘。
        # 这样 `yan_n_ex` 会归到 `yan_n`（清单里确实有 yan_n），而不是 `yan_n` 之外的野路径。
        base_names = ({p.split('/', 1)[1].lower() for p in mapping
                       if p.startswith('painting/')
                       and not p.endswith(('_tex', '-mesh'))}
                      if item == 'painting' else set())
        if not targets:
            warn(f'清单里没有 {prefix}/ 开头的资源')
            continue
        path_map = {hashlib.md5(p.encode()).hexdigest(): p for p in mapping}
        face_map = {}
        if item == 'painting' and not args.no_face:
            face_map = get_list(CATEGORY_LIST['paintingface'])
        scoped = bool(used) and item in USED_SCOPED
        log(f'== {item}' + (f'（源 {prefix}）' if prefix != item else '')
            + f': {len(targets)} 个资源' + ('，按引用集过滤' if scoped else ''))

        done = 0
        for path, info in sorted(targets.items()):
            # 盘点模式不吃 limit：要的是全量口径，不是"这一轮打算做几个"
            if not args.plan and args.limit and done >= args.limit:
                break
            # 立绘的贴图包和网格包是依赖，不单独产出
            if item == 'painting' and path.endswith(('_tex', '-mesh')):
                continue
            name = path.split('/', 1)[1].lower()
            # 分片：crc32 而不是 hash()，后者按进程随机化，换一次进程分片就变了
            if shard_n > 1 and zlib.crc32(name.encode()) % shard_n != shard_i:
                report['other_shard'] += 1
                continue
            # 和谐版资源一律不要：名字里带 `_hx` 的立绘、图标、表情全跳过。
            # 对照旧前端仓库 public/（2,159 个 painting 目录、0 个含 _hx）确认过，
            # 站点从不收录这类资源，属于硬规则。放在引用集判断之前，
            # 这样 --scope all 也不会把它们导出来。
            if is_censored(name):
                report['censored'] += 1
                if scoped and name in used:
                    warn(f'{path} 是和谐版但被 data 引用了 —— 跳过会缺图，需要人工确认')
                continue
            # `_n` 变体（`2b_n` / `yan_n` / `2b_n_hx` …）是独立包，站点从不收录：
            # 旧仓库 2,159 个目录含 `_n` 的 0 个，当前引用集里也是 0 个。
            # 放在引用集判断之前，所以 --scope all 也不会去下这些包。
            # 只管立绘目录，不管包内图层（nengdai_idol 里那个 _n 图层要留）。
            if item == 'painting' and is_n_variant(name):
                report['n_variant'] += 1
                if scoped and name in used:
                    warn(f'{path} 是 _n 变体但被 data 引用了 —— 跳过会缺图，需要人工确认')
                continue
            # `_asmr` 皮肤（`hu_2_asmr` …）：立绘内容就是本体那张，只是挂了语音，
            # 收录只会让前端列出两条同名皮肤。2026-10-23 起数据侧一并剔除，
            # 所以这里也不会被引用集命中；放在引用集判断之前是为了防 `--scope all`。
            if item in ('painting', 'spine') and is_asmr(name):
                report['asmr'] += 1
                if scoped and name in used:
                    warn(f'{path} 是 _asmr 皮肤但被 data 引用了 —— 跳过会缺图，需要人工确认')
                continue
            # 改造版（`<name>_ex`）是独立资源包，本身不进引用集，跟随本体：
            # 本体被 data 引用就导，否则跳过。
            is_ex = name.endswith('_ex') and name[:-3] in base_names
            scope_name = name[:-3] if is_ex else name
            if scoped and scope_name not in used:
                report['unused'] += 1
                continue

            face_path = f'paintingface/{name}'
            face_info = face_map.get(face_path) if face_map else None
            key = f'{item}:{path}:{face_info["md5"] if face_info else "-"}'

            if item == 'painting':
                marker_file = (public / 'painting' / scope_name / f'{name}.json'
                               if is_ex else
                               public / 'painting' / name / f'{name}.json')
            elif item == 'spine':
                # 目录名取自包内的贴图名（`yxt_bataiB`），而清单名是小写的
                # `yxt_bataib_skeletondata` —— 下载前推不出真实路径，所以不设 marker。
                # 代价：21 个包、合计几 MB，每轮最多重下重传一次。想省这点带宽，
                # 得先让远端清单能被反查到贴图名，不值当。
                marker_file = None
            else:
                marker_file = public / item / f'{name}.png'

            # 盘点：判据只看 state 里的 md5 是否与当前清单一致。
            # 刻意不看 marker_file.exists() —— CI 是干净 checkout，产物本来就不在
            # 磁盘上，带了这一半判据会把"state 已是最新"的资源全部误算成待处理。
            # 这样得到的是**下界**：远端对象若丢失也会多出一些真实工作量，
            # 但那属于自愈范畴，不该影响分片决策。
            if args.plan:
                if prev.get(key) != info['md5']:
                    report['pending'] += 1
                    report['pending_bytes'] += info['size']
                else:
                    report['skipped'] += 1
                continue

            if (prev.get(key) == info['md5']
                    and (marker_file is None or marker_file.exists())
                    and not args.force):
                report['skipped'] += 1
                continue
            # 播种：产物已经在磁盘上，但 state 里没有这条记录 —— 说明这份资源是别的
            # 途径入库的（最典型是换了仓库，`actions/cache` 不跟着走）。
            # 不做这一步，首次运行会把已存在的几十 GB 全部重下一遍，
            # 而托管 runner 只有 14 GB 磁盘，必然中途写满。
            #
            # `key not in prev` 这个条件是关键：它把播种限制在「从没见过这个资源」上。
            # 不加的话，上游更新（key 已在 prev、md5 已变）也会落到这里被跳过，
            # 结果就是资源永远停在搬家那天的版本。
            if args.seed and key not in prev and marker_file.exists() and not args.force:
                prev[key] = info['md5']
                report['skipped'] += 1
                report['seeded'] += 1
                continue

            cached = cache / path
            if args.dry_run:
                log(f'  [dry-run] {path} {info["size"]}B -> {public / item / name}')
                done += 1
                continue

            try:
                if not cached.exists() or args.force:
                    download_bundle(cdn, info['md5'], cached, info['size'],
                                    rel_path=path, apk_reader=apk_reader)
                dep_paths: list[str] = []
                if item == 'painting':
                    if dep_manifest is None:
                        dep_manifest = load_dependencies_manifest(
                            get_list('az'), cdn, cache, apk_reader)
                    dep_paths = [d for d in dep_manifest.get(path.lower(), [])
                                 if d in mapping]
                    if not dep_paths:
                        dep_paths = self_deps(cached, path_map)
                    for dep in dep_paths:
                        dep_info = mapping.get(dep)
                        if not dep_info:
                            continue
                        dep_file = cache / dep
                        if not dep_file.exists() or args.force:
                            download_bundle(cdn, dep_info['md5'], dep_file,
                                            dep_info['size'], rel_path=dep,
                                            apk_reader=apk_reader)
                if item == 'spine':
                    spine = export_spine_bundle(cached, public / 'spine', name,
                                                quiet_missing=True)
                    if spine is None:
                        # 极少数 SBP 去重把 spine 贴图/文本拆到了依赖包（az 或 painting 清单）
                        if dep_manifest is None:
                            dep_manifest = load_dependencies_manifest(
                                get_list('az'), cdn, cache, apk_reader)
                        skip_deps = {'custom_builtin', 'shader', 'spinematerials', 'spineshader'}
                        extra_deps = [d for d in dep_manifest.get(path.lower(), [])
                                      if d not in skip_deps]
                        dep_files: list[Path] = []
                        for dep in extra_deps:
                            dep_info = mapping.get(dep) or get_list('painting').get(dep)
                            if not dep_info:
                                continue
                            dep_file = cache / dep
                            if not dep_file.exists() or args.force:
                                download_bundle(cdn, dep_info['md5'], dep_file,
                                                dep_info['size'], rel_path=dep,
                                                apk_reader=apk_reader)
                            dep_files.append(dep_file)
                        spine = export_spine_bundle(cached, public / 'spine', name,
                                                    dep_files=dep_files)
                    if spine is None:
                        report['failed'] += 1
                        failures.append({'path': path, 'item': item,
                                         'size': info['size'],
                                         'reason': '导出跳过（原因见上面那条 warning）'})
                        continue
                    _spine_name, files = spine
                elif item == 'painting':
                    face_bundle = None
                    if face_info:
                        face_bundle = cache / face_path
                        if not face_bundle.exists() or args.force:
                            download_bundle(cdn, face_info['md5'], face_bundle,
                                            face_info['size'], rel_path=face_path,
                                            apk_reader=apk_reader)
                    result = export_painting(cached, cache, path_map, cdn,
                                             public, name, face_bundle,
                                             out_dir=scope_name if is_ex else None,
                                             dep_paths=dep_paths)
                    files = result['files']
                    if result['skipped']:
                        log(f'  {name}: 跳过图层 {result["skipped"]}')
                else:
                    files = export_texture_bundle(cached, public / item, name)
            except Exception as exc:
                warn(f'{path} 处理失败: {type(exc).__name__}: {exc}')
                report['failed'] += 1
                failures.append({'path': path, 'item': item, 'size': info['size'],
                                 'reason': f'{type(exc).__name__}: {exc}'})
                continue
            if files is None:
                # 包里没有 Texture2D（纯 prefab）。不是失败，但必须记进 state，
                # 否则每轮都会重试、每轮都报一次失败。
                log(f'  {path}: 无贴图，跳过')
                report['no_texture'] += 1
                prev[key] = info['md5']
                continue
            if not files:
                # 一定要留痕：这个分支以前只把计数加一，结果 2026-10-22 那轮
                # 报「失败 1」却完全查不到是哪个资源、为什么。
                warn(f'{path} 处理失败: 有贴图但一张也没导出来'
                     f'（bundle {info["size"]} B）')
                report['failed'] += 1
                failures.append({'path': path, 'item': item, 'size': info['size'],
                                 'reason': '有贴图但一张也没导出来'})
                continue
            written.extend(files)
            report['changed' if key in prev else 'new'] += 1
            prev[key] = info['md5']
            report['files'] += len(files)
            done += 1
            if done % 20 == 0:
                log(f'  已处理 {done} 个')

    # 盘点：只报数，不写 state、不写清单。调用方拿这个数决定分几片。
    if args.plan:
        log(f'盘点结果：待处理 {report["pending"]} 个 / '
            f'{report["pending_bytes"] / 1048576:.1f} MB（主体包，不含依赖），'
            f'已是最新 {report["skipped"]} 个，未被引用 {report["unused"]} 个')
        set_output(pending=report['pending'],
                   pending_bytes=report['pending_bytes'],
                   up_to_date=report['skipped'])
        return 0

    if not args.dry_run:
        Path(args.state).parent.mkdir(parents=True, exist_ok=True)
        Path(args.state).write_text(
            json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True), 'u8')

    # 只列本次真正写出的文件。commit.py 按清单 add，不碰工作区里没落盘的历史资产。
    if args.report_files:
        target = Path(args.report_files)
        target.parent.mkdir(parents=True, exist_ok=True)
        root = Path.cwd().resolve()
        entries = []
        for p in written:
            try:
                entries.append(p.resolve().relative_to(root).as_posix())
            except ValueError:
                entries.append(p.as_posix())
        target.write_bytes(b''.join(i.encode('u8') + b'\0' for i in entries))
        log(f'写出文件清单 {target}: {len(entries)} 个')

    # 失败名单单独落盘：进了 artifact 才能跨 job 汇总，也不用在几万行日志里翻。
    # 失败项刻意不写 state，下一轮会自己重试，所以这个文件只是"这一轮谁没过"。
    if args.report_failures:
        ftarget = Path(args.report_failures)
        ftarget.parent.mkdir(parents=True, exist_ok=True)
        ftarget.write_text(json.dumps(
            {'shard': args.shard or '1/1', 'server': server, 'failures': failures},
            ensure_ascii=False, indent=1), 'u8')
        log(f'失败名单 {ftarget}: {len(failures)} 个')

    if failures:
        # 全量重跑时若上游挂了，失败可能是几千个 —— 日志刷屏会把真正的原因埋掉，
        # 所以只列前 20 条，全量看 json。
        log(f'失败明细（共 {len(failures)} 个，以下最多列 20 条）：')
        for f in failures[:20]:
            log(f'  × {f["path"]}（{f["item"]}, {f["size"]} B）{f["reason"]}')

    log(f'完成: 新增 {report["new"]}, 变更 {report["changed"]}, '
        f'跳过 {report["skipped"]}, 失败 {report["failed"]}, '
        f'无贴图 {report["no_texture"]}, 和谐版 {report["censored"]}, '
        f'_n 变体 {report["n_variant"]}, _asmr 皮肤 {report["asmr"]}, '
        f'未被引用 {report["unused"]}'
        + (f', 他片 {report["other_shard"]}' if shard_n > 1 else ''))
    if report['seeded']:
        log(f'  其中 {report["seeded"]} 个是状态播种（产物已在磁盘，只补 state 记录）')
    if apk_reader and apk_reader.hits:
        log(f'  其中 {apk_reader.hits} 个包经 CDN 404 回退从底包 APK Range 提取')
    append_summary(
        '### 资源提取\n'
        f'- 版本：`{server}` `{version["versions"].get("az", {}).get("version")}`'
        f'（painting `{version["versions"].get("painting", {}).get("version")}`）\n'
        f'- 分片：`{args.shard or "1/1"}`\n'
        f'- 新增 `{report["new"]}` / 变更 `{report["changed"]}` / '
        f'跳过 `{report["skipped"]}` / 失败 `{report["failed"]}`\n'
        f'- 未被 data 引用而跳过 `{report["unused"]}`\n'
        f'- 写入文件 {report["files"]} 个\n'
        f'- 安装包：{apk}\n'
    )
    set_output(
        changed='true' if (report['new'] or report['changed']) else 'false',
        new=report['new'], changed_count=report['changed'], failed=report['failed'],
        files=report['files'], written=len(written),
    )
    return 0


def self_deps(bundle: Path, path_map: dict) -> list[str]:
    """读布局包声明的依赖，反查回资源路径"""
    import UnityPy
    try:
        env = UnityPy.load(str(bundle))
        sf = next(iter(env.objects)).assets_file
        res = []
        for ext in sf.externals:
            cab = ext.name
            if cab.lower().startswith('cab-'):
                rel = path_map.get(cab[4:].lower())
                if rel:
                    res.append(rel)
        return res
    except Exception as exc:
        warn(f'{bundle.name} 依赖解析失败: {exc}')
        return []


if __name__ == '__main__':
    raise SystemExit(main())
