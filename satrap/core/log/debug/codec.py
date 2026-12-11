"""
诊断正文的不可变共享编码

消息正文按内容共享, 有序列表通过固定块和二叉目录共享前缀,
避免每个节点完整复制历史引用, 原始用户 JSON 与内部节点类型分离
"""
from __future__ import annotations

from collections.abc import Sequence
import hashlib
import json
import sqlite3
import zlib
from typing import cast

from satrap.core.type.debug import DebugData

KEYFRAME_BLOCK = 32
MAX_DELTA_DEPTH = 16
_SQL_CHUNK = 400


def encoded_json(value: DebugData) -> bytes:
    """
    固定诊断 JSON 编码, 保留消息顺序且拒绝非有限数值

    参数:
    - value: 已在采集边界冻结的 JSON 数据

    返回:
    - 可用于共享摘要的 UTF-8 字节
    """
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


SequenceHint = tuple[str, tuple[str, ...], int]


class DebugBodyCodec:
    """在调用方短事务中保存正文和引用关系, 不持有业务数据库"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        """
        绑定当前批次连接, 已见与主键缓存在本批有效

        参数:
        - connection: 诊断数据库连接
        """
        self.db = connection
        self._seen: set[str] = set()
        self._id_cache: dict[str, int] = {}

    @staticmethod
    def initialize(db: sqlite3.Connection) -> None:
        """
        创建独立正文池及有向引用边

        参数:
        - db: 已开启外键校验的连接
        """
        db.executescript("""
            CREATE TABLE IF NOT EXISTS debug_bodies (
                id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, encoding TEXT NOT NULL,
                raw_bytes INTEGER NOT NULL, body BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS debug_body_edges (
                parent INTEGER NOT NULL REFERENCES debug_bodies(id) ON DELETE CASCADE,
                child INTEGER NOT NULL REFERENCES debug_bodies(id) ON DELETE CASCADE,
                PRIMARY KEY(parent, child)
            ) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS debug_body_children ON debug_body_edges(child);
        """)

    def _ensure_ids(self, keys: Sequence[str]) -> dict[str, int]:
        """批量查询并缓存节点主键 ID, 减少重复主键检索"""
        missing = [item for item in dict.fromkeys(keys) if item not in self._id_cache]
        for offset in range(0, len(missing), _SQL_CHUNK):
            chunk = missing[offset:offset + _SQL_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            for key, node_id in self.db.execute(
                f"SELECT key, id FROM debug_bodies WHERE key IN ({placeholders})", chunk
            ):
                self._id_cache[key] = node_id
        return self._id_cache

    def _known_id(self, key: str) -> int | None:
        """校验给定摘要是否仍在当前诊断库中存在"""
        if not key:
            return None
        return self._ensure_ids((key,)).get(key)

    def _put(self, kind: str, value: DebugData, children: tuple[str, ...] = ()) -> str:
        """
        保存有类型标识的不可变节点

        参数:
        - kind: 内部节点类型, 不由用户正文决定
        - value: 节点资料
        - children: 已保存的子节点摘要

        返回:
        - 包含格式版本和类型的内容摘要
        """
        raw = encoded_json(value)
        key = hashlib.sha256(b"debug-v1\0" + kind.encode("ascii") + b"\0" + raw).hexdigest()
        if key not in self._seen:
            compressed = zlib.compress(raw, 1) if len(raw) >= 256 else raw
            use_compressed = len(compressed) + 16 < len(raw)
            self.db.execute(
                "INSERT OR IGNORE INTO debug_bodies(key,kind,encoding,raw_bytes,body) VALUES(?,?,?,?,?)",
                (key, kind, "zlib1" if use_compressed else "json", len(raw), compressed if use_compressed else raw),
            )
            if children:
                unique_children = tuple(dict.fromkeys(children))
                ids = self._ensure_ids((key, *unique_children))
                parent_id = ids[key]
                self.db.executemany(
                    "INSERT OR IGNORE INTO debug_body_edges VALUES(?,?)",
                    ((parent_id, ids[child]) for child in unique_children),
                )
            self._seen.add(key)
        return key

    def _sequence_hashes(self, msg_hashes: Sequence[str]) -> str:
        """将已落盘的消息摘要按有限分块与平衡二叉目录组织为基线快照"""
        if not msg_hashes:
            return self._put("sequence_leaf", [])
        blocks: list[str] = []
        for offset in range(0, len(msg_hashes), KEYFRAME_BLOCK):
            chunk = tuple(msg_hashes[offset:offset + KEYFRAME_BLOCK])
            blocks.append(self._put("sequence_leaf", list(chunk), chunk))

        def directory(start: int, stop: int) -> str:
            """按最大二次幂前缀建立稳定二叉目录"""
            size = stop - start
            if size == 1:
                return blocks[start]
            prefix = 1 << ((size - 1).bit_length() - 1)
            left, right = directory(start, start + prefix), directory(start + prefix, stop)
            return self._put("sequence_branch", [left, right], (left, right))

        return directory(0, len(blocks))

    def _encode_sequence(
        self,
        msg_hashes: tuple[str, ...],
        hints: Sequence[SequenceHint],
    ) -> tuple[str, SequenceHint, SequenceHint | None]:
        """优先构建 Parent-Delta 节点, 超过深度或新分支时回落为有限基线 + 前缀共享"""
        if not msg_hashes:
            seq_key = self._put("sequence_leaf", [])
            return seq_key, (seq_key, msg_hashes, 0), None

        n = len(msg_hashes)
        best_exact: str | None = None
        best_append: tuple[int, int, str] | None = None  # (-prefix_len, depth, seq_key)
        best_fork: tuple[int, str] | None = None  # (prefix_len, base_prefix_hashes_match)

        for hint_key, hint_hashes, hint_depth in hints:
            m = len(hint_hashes)
            limit = m if m < n else n
            prefix = 0
            while prefix < limit and hint_hashes[prefix] == msg_hashes[prefix]:
                prefix += 1
            if prefix == 0:
                continue
            if prefix == m == n and self._known_id(hint_key) is not None:
                best_exact = hint_key
                break
            if prefix == m and m < n and hint_depth < MAX_DELTA_DEPTH and self._known_id(hint_key) is not None:
                cand = (-prefix, hint_depth, hint_key)
                if best_append is None or cand < best_append:
                    best_append = cand
            elif prefix >= 2 and prefix < m and (best_fork is None or prefix > best_fork[0]):
                best_fork = (prefix, hint_key)

        if best_exact is not None:
            return best_exact, (best_exact, msg_hashes, 0), None

        if best_append is not None:
            neg_p, depth, base_key = best_append
            appended = msg_hashes[-neg_p:]
            delta_key = self._put(
                "seq_delta",
                {"base": base_key, "append": list(appended), "len": n},
                (base_key, *appended),
            )
            return delta_key, (delta_key, msg_hashes, depth + 1), None

        if best_fork is not None:
            prefix = best_fork[0]
            prefix_hashes = msg_hashes[:prefix]
            prefix_key = self._sequence_hashes(prefix_hashes)
            appended = msg_hashes[prefix:]
            delta_key = self._put(
                "seq_delta",
                {"base": prefix_key, "append": list(appended), "len": n},
                (prefix_key, *appended),
            )
            return delta_key, (delta_key, msg_hashes, 1), (prefix_key, prefix_hashes, 0)

        kf_key = self._sequence_hashes(msg_hashes)
        return kf_key, (kf_key, msg_hashes, 0), None

    def put_with_hint(
        self,
        value: DebugData,
        *,
        hints: Sequence[SequenceHint] = (),
    ) -> tuple[str, SequenceHint | None, SequenceHint | None]:
        """
        结合历史序列提示写入正文, 在工具循环与分支场景生成增量 Tree 并保留独立还原能力

        参数:
        - value: 已脱敏且有界的实际正文
        - hints: 候选历史序列提示 (seq_key, msg_hashes, delta_depth)

        返回:
        - (根正文摘要, 当前序列提示, 可选公共前缀提示)
        """
        sequence_key = "input" if isinstance(value, dict) and isinstance(value.get("input"), list) else "messages"
        if isinstance(value, dict) and isinstance(value.get(sequence_key), list):
            messages = cast(list[DebugData], value[sequence_key])
            fields = self._put("json", {name: item for name, item in value.items() if name != sequence_key})
            msg_hashes = tuple(self._put("json", msg) for msg in messages)
            seq_key, seq_state, prefix_state = self._encode_sequence(msg_hashes, hints)
            node: dict[str, DebugData] = {"fields": fields, "messages": seq_key}
            if sequence_key != "messages":
                node["sequence_key"] = sequence_key
            return self._put("request", node, (fields, seq_key)), seq_state, prefix_state
        return self._put("json", value), None, None

    def put(self, value: DebugData) -> str:
        """
        共享实际请求中的消息与固定参数

        参数:
        - value: 已脱敏且有界的实际正文

        返回:
        - 可独立还原的根节点摘要, 不依赖当前聊天历史
        """
        key, _, _ = self.put_with_hint(value, hints=())
        return key

    @staticmethod
    def _validate_key(key: str) -> None:
        """校验 64 位小写十六进制内容摘要格式"""
        if len(key) != 64 or any(char not in "0123456789abcdef" for char in key):
            raise ValueError("诊断正文标识无效")

    @staticmethod
    def _decode_blob(identity: str, kind: str, encoding: str, raw_bytes: int, body: bytes, max_bytes: int) -> DebugData:
        """解压并校验单个不可变节点的内容与完整性摘要"""
        if not 0 <= raw_bytes <= max_bytes:
            raise ValueError("诊断正文长度无效")
        if encoding == "zlib1":
            inflater = zlib.decompressobj()
            raw = inflater.decompress(body, raw_bytes + 1)
            if not inflater.eof or inflater.unused_data or inflater.unconsumed_tail:
                raise ValueError("诊断压缩正文无效")
        elif encoding == "json":
            raw = body
        else:
            raise ValueError("诊断正文编码不支持")
        if len(raw) != raw_bytes or hashlib.sha256(b"debug-v1\0" + kind.encode("ascii") + b"\0" + raw).hexdigest() != identity:
            raise ValueError("诊断正文完整性校验失败")
        return cast(DebugData, json.loads(raw))

    def _fetch_blobs(self, keys: Sequence[str], max_bytes: int) -> tuple[dict[str, tuple[str, DebugData]], dict[str, int]]:
        """批量读取并校验给定键集合, 消除逐节点 N+1 SQL"""
        unique = list(dict.fromkeys(keys))
        decoded: dict[str, tuple[str, DebugData]] = {}
        sizes: dict[str, int] = {}
        if not unique:
            return decoded, sizes
        meta_rows: list[tuple[str, str, str, int, int, bytes]] = []
        for offset in range(0, len(unique), _SQL_CHUNK):
            chunk = unique[offset:offset + _SQL_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            meta_rows.extend(self.db.execute(
                f"SELECT key, kind, encoding, raw_bytes, length(body), body FROM debug_bodies WHERE key IN ({placeholders})",
                chunk,
            ).fetchall())
        if len(meta_rows) != len(unique):
            raise ValueError("诊断正文不存在或已被清理")
        if any(r[3] < 0 or r[4] < 0 for r in meta_rows) or sum(max(r[3], r[4]) for r in meta_rows) > max_bytes:
            raise ValueError("诊断正文解码预算不足")
        for identity, kind, encoding, raw_bytes, _, body in meta_rows:
            decoded[identity] = (kind, self._decode_blob(identity, kind, encoding, raw_bytes, body, max_bytes))
            sizes[identity] = raw_bytes
        return decoded, sizes

    def read(self, key: str, *, max_bytes: int = 64_000_000) -> DebugData:
        """
        批量读取有界引用集合并校验正文摘要

        参数:
        - key: 经事件关联校验后传入的根摘要
        - max_bytes: 允许解码的唯一节点原始字节合计

        返回:
        - 原始 JSON 值; 缺失, 损坏, 超预算或循环引用时拒绝读取
        """
        self._validate_key(key)
        rows = self.db.execute("""
            WITH RECURSIVE reachable(id) AS (
                SELECT id FROM debug_bodies WHERE key=? UNION SELECT e.child FROM debug_body_edges e JOIN reachable r ON e.parent=r.id LIMIT 50001
            ) SELECT b.key,b.kind,b.encoding,b.raw_bytes,length(b.body) FROM debug_bodies b
              JOIN reachable r ON b.id=r.id LIMIT 50001
        """, (key,)).fetchall()
        if not rows or len(rows) > 50000:
            raise ValueError("诊断正文不存在或引用数量超限")
        if any(row[3] < 0 or row[4] < 0 for row in rows) or sum(max(row[3], row[4]) for row in rows) > max_bytes:
            raise ValueError("诊断正文解码预算不足")
        decoded: dict[str, tuple[str, DebugData]] = {}
        sizes: dict[str, int] = {}
        keys_to_fetch = [row[0] for row in rows]
        raw_blobs: dict[str, bytes] = {}
        for offset in range(0, len(keys_to_fetch), _SQL_CHUNK):
            chunk = keys_to_fetch[offset:offset + _SQL_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            for item_key, body in self.db.execute(
                f"SELECT key, body FROM debug_bodies WHERE key IN ({placeholders})", chunk
            ):
                raw_blobs[item_key] = body
        for identity, kind, encoding, raw_bytes, _ in rows:
            body = raw_blobs.get(identity)
            if body is None:
                raise ValueError("诊断正文不存在或已被清理")
            decoded[identity] = (kind, self._decode_blob(identity, kind, encoding, raw_bytes, body, max_bytes))
            sizes[identity] = raw_bytes
        active: set[str] = set()
        expansion = [max_bytes, 100000]

        def restore(identity: str) -> DebugData:
            """
            还原受控节点类型, 不解释用户 JSON 中的相似标记

            参数:
            - identity: 当前节点摘要

            返回:
            - 消息或列表原文
            """
            if identity in active or len(active) > 64 or identity not in decoded:
                raise ValueError("诊断正文引用缺失或循环")
            expansion[1] -= 1
            if expansion[1] < 0:
                raise ValueError("诊断正文展开次数超限")
            active.add(identity)
            kind, value = decoded[identity]
            if kind in {"sequence_leaf", "sequence_branch"}:
                if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                    raise ValueError("诊断序列格式无效")
                items: list[DebugData] = []
                for child in value:
                    part = restore(cast(str, child))
                    if kind == "sequence_branch":
                        if not isinstance(part, list):
                            raise ValueError("诊断序列目录无效")
                        items.extend(part)
                    else:
                        items.append(part)
                result: DebugData = items
            elif kind == "seq_delta":
                if not isinstance(value, dict) or not isinstance(value.get("base"), str) or not isinstance(value.get("append"), list):
                    raise ValueError("诊断增量序列格式无效")
                append_keys = value["append"]
                if any(not isinstance(item, str) for item in append_keys):
                    raise ValueError("诊断增量序列引用无效")
                base_list = restore(cast(str, value["base"]))
                if not isinstance(base_list, list):
                    raise ValueError("诊断增量基线无效")
                result = [*base_list, *(restore(cast(str, child)) for child in append_keys)]
            elif kind == "request":
                if not isinstance(value, dict) or not isinstance(value.get("fields"), str) or not isinstance(value.get("messages"), str):
                    raise ValueError("诊断模型请求格式无效")
                fields, messages = restore(cast(str, value["fields"])), restore(cast(str, value["messages"]))
                if not isinstance(fields, dict) or not isinstance(messages, list):
                    raise ValueError("诊断模型请求引用无效")
                sequence_key = value.get("sequence_key", "messages")
                if sequence_key not in {"messages", "input"}:
                    raise ValueError("诊断模型请求字段无效")
                result = {**fields, cast(str, sequence_key): messages}
            elif kind == "json":
                expansion[0] -= sizes[identity]
                if expansion[0] < 0:
                    raise ValueError("诊断正文展开字节超限")
                result = value
            else:
                raise ValueError("诊断正文类型不支持")
            active.remove(identity)
            return result

        return restore(key)

    def _load_structural(
        self,
        key: str,
        *,
        max_bytes: int,
        cache: dict[str, tuple[str, DebugData]] | None = None,
    ) -> dict[str, tuple[str, DebugData]]:
        """仅加载与校验非叶子结构节点 (request / seq_delta / sequence_branch / sequence_leaf)"""
        self._validate_key(key)
        rows = self.db.execute("""
            WITH RECURSIVE reachable(id) AS (
                SELECT id FROM debug_bodies WHERE key=? AND kind<>'json'
                UNION
                SELECT e.child FROM debug_body_edges e
                JOIN reachable r ON e.parent=r.id
                JOIN debug_bodies c ON c.id=e.child
                WHERE c.kind<>'json'
                LIMIT 50001
            ) SELECT b.key, b.kind, b.encoding, b.raw_bytes, length(b.body)
              FROM debug_bodies b JOIN reachable r ON b.id=r.id LIMIT 50001
        """, (key,)).fetchall()
        if not rows:
            # 根节点本身可能是 json 类型, 验证是否存在
            present = self.db.execute("SELECT 1 FROM debug_bodies WHERE key=?", (key,)).fetchone()
            if present is None:
                raise ValueError("诊断正文不存在或已被清理")
            return {}
        if len(rows) > 50000:
            raise ValueError("诊断正文引用数量超限")
        if any(row[3] < 0 or row[4] < 0 for row in rows) or sum(max(row[3], row[4]) for row in rows) > max_bytes:
            raise ValueError("诊断正文解码预算不足")
        nodes = cache if cache is not None else {}
        missing_keys = [row[0] for row in rows if row[0] not in nodes]
        raw_blobs: dict[str, bytes] = {}
        for offset in range(0, len(missing_keys), _SQL_CHUNK):
            chunk = missing_keys[offset:offset + _SQL_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            for item_key, body in self.db.execute(
                f"SELECT key, body FROM debug_bodies WHERE key IN ({placeholders})", chunk
            ):
                raw_blobs[item_key] = body
        for identity, kind, encoding, raw_bytes, _ in rows:
            if identity in nodes:
                continue
            body = raw_blobs.get(identity)
            if body is None:
                raise ValueError("诊断正文不存在或已被清理")
            nodes[identity] = (kind, self._decode_blob(identity, kind, encoding, raw_bytes, body, max_bytes))
        return nodes

    @staticmethod
    def _flatten_sequence_hashes(seq_key: str, structural: dict[str, tuple[str, DebugData]]) -> list[str]:
        """仅基于结构节点哈希树展开有序消息摘要列表, 不解码任何消息正文"""
        active: set[str] = set()
        steps = [100000]

        def walk(identity: str) -> list[str]:
            if identity in active or len(active) > 64 or identity not in structural:
                raise ValueError("诊断正文引用缺失或循环")
            steps[0] -= 1
            if steps[0] < 0:
                raise ValueError("诊断正文展开次数超限")
            active.add(identity)
            kind, value = structural[identity]
            if kind == "sequence_leaf":
                if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                    raise ValueError("诊断序列格式无效")
                out = list(cast(list[str], value))
            elif kind == "sequence_branch":
                if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                    raise ValueError("诊断序列格式无效")
                out = []
                for child in value:
                    out.extend(walk(cast(str, child)))
            elif kind == "seq_delta":
                if not isinstance(value, dict) or not isinstance(value.get("base"), str) or not isinstance(value.get("append"), list):
                    raise ValueError("诊断增量序列格式无效")
                append_keys = value["append"]
                if any(not isinstance(item, str) for item in append_keys):
                    raise ValueError("诊断增量序列引用无效")
                out = [*walk(cast(str, value["base"])), *cast(list[str], append_keys)]
            else:
                raise ValueError("诊断序列节点类型无效")
            active.remove(identity)
            return out

        return walk(seq_key)

    def read_delta(self, key: str, previous_key: str = "", *, max_bytes: int = 64_000_000) -> DebugData:
        """
        生成模型输入的浏览增量, 优先通过 Tree / Delta 哈希剪枝跳过未变更历史节点

        参数:
        - key: 当前已授权正文根
        - previous_key: 同请求同父步骤内的上一份模型输入, 首次调用为空
        - max_bytes: 两份快照合计解码预算, 默认 64 MB

        返回:
        - 新增或变更的消息及参数, 无消息列表的正文原样返回
        """
        budget = max_bytes // 2
        structural: dict[str, tuple[str, DebugData]] = {}
        self._load_structural(key, max_bytes=budget, cache=structural)
        if key not in structural or structural[key][0] != "request":
            return self.read(key, max_bytes=budget)
        cur_root = structural[key][1]
        if not isinstance(cur_root, dict) or not isinstance(cur_root.get("fields"), str) or not isinstance(cur_root.get("messages"), str):
            raise ValueError("诊断模型请求格式无效")
        sequence_key = cur_root.get("sequence_key", "messages")
        if sequence_key not in {"messages", "input"}:
            raise ValueError("诊断模型请求字段无效")
        cur_fields_key = cast(str, cur_root["fields"])
        cur_hashes = self._flatten_sequence_hashes(cast(str, cur_root["messages"]), structural)

        prev_fields_key: str | None = None
        prev_hashes: list[str] | None = None
        unavailable = False
        if previous_key:
            try:
                self._load_structural(previous_key, max_bytes=budget, cache=structural)
                if previous_key in structural and structural[previous_key][0] == "request":
                    prev_root = structural[previous_key][1]
                    if (
                        isinstance(prev_root, dict)
                        and prev_root.get("sequence_key", "messages") == sequence_key
                        and isinstance(prev_root.get("fields"), str)
                        and isinstance(prev_root.get("messages"), str)
                    ):
                        prev_fields_key = cast(str, prev_root["fields"])
                        prev_hashes = self._flatten_sequence_hashes(cast(str, prev_root["messages"]), structural)
            except ValueError:
                unavailable = True   # 旧正文缺失不伪装为没有变化, 当前快照仍可单独浏览
                prev_fields_key = None
                prev_hashes = None

        prefix, suffix = 0, 0
        if prev_hashes is not None:
            limit = min(len(cur_hashes), len(prev_hashes))
            while prefix < limit and cur_hashes[prefix] == prev_hashes[prefix]:
                prefix += 1
            while suffix < limit - prefix and cur_hashes[-1 - suffix] == prev_hashes[-1 - suffix]:
                suffix += 1
            removed = len(prev_hashes) - prefix - suffix
            basis = "previous_model_input"
            target_hashes = cur_hashes[prefix:len(cur_hashes) - suffix if suffix else len(cur_hashes)]
            fields_to_fetch = () if cur_fields_key == prev_fields_key else (cur_fields_key, cast(str, prev_fields_key))
            decoded, _ = self._fetch_blobs([*target_hashes, *fields_to_fetch], max_bytes)
            delta_messages = [decoded[h][1] for h in target_hashes]
            if cur_fields_key == prev_fields_key:
                changed: dict[str, DebugData] = {}
                removed_parameters: list[DebugData] = []
            else:
                cur_fields = cast(dict[str, DebugData], decoded[cur_fields_key][1])
                prev_fields = cast(dict[str, DebugData], decoded[cast(str, prev_fields_key)][1])
                changed = {
                    name: value for name, value in cur_fields.items()
                    if name not in prev_fields or prev_fields[name] != value
                }
                removed_parameters = [name for name in prev_fields if name not in cur_fields]
        else:
            # 仅从尾部小批解码寻找最近一条 user 消息, 不解码整段旧历史
            last_user: int | None = None
            end = len(cur_hashes)
            decoded_tail: dict[str, tuple[str, DebugData]] = {}
            while end > 0 and last_user is None:
                start = max(0, end - 8)
                chunk_hashes = cur_hashes[start:end]
                part_decoded, _ = self._fetch_blobs(chunk_hashes, max_bytes)
                decoded_tail.update(part_decoded)
                for idx in range(end - 1, start - 1, -1):
                    msg = part_decoded[cur_hashes[idx]][1]
                    if isinstance(msg, dict) and msg.get("role") == "user":
                        last_user = idx
                        break
                end = start
            prefix = last_user if last_user is not None else 0
            removed = 0
            basis = "latest_user_message" if last_user is not None else "initial_input"
            target_hashes = cur_hashes[prefix:]
            missing_tail = [h for h in target_hashes if h not in decoded_tail]
            fields_decoded, _ = self._fetch_blobs([cur_fields_key, *missing_tail], max_bytes)
            decoded_tail.update(fields_decoded)
            delta_messages = [decoded_tail[h][1] for h in target_hashes]
            changed = dict(cast(dict[str, DebugData], decoded_tail[cur_fields_key][1]))
            removed_parameters = []

        return {
            "view": "delta",
            "basis": basis,
            "baseline_unavailable": unavailable,
            "sequence_key": sequence_key,
            "total_messages": len(cur_hashes),
            "hidden_prefix_messages": prefix,
            "hidden_suffix_messages": suffix,
            "removed_messages": removed,
            "messages": delta_messages,
            "changed_parameters": changed,
            "removed_parameters": removed_parameters,
        }
