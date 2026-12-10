"""M1 检索层:三路召回 + RRF 融合 + 问答置信度门控。

针对 M0 基线缺陷 D1/D2:
- D1(中文检索失效):FTS5 unicode61 把连续中文当单 token。这里增加一路
  「中文双字(bigram)FTS」腿,把查询与文档都切成滑动双字后匹配;
  另加一路纯 stdlib 的字符 n-gram 哈希嵌入向量腿(无第三方依赖、离线可用)。
- D2(无答案防护弱):confidence() 只在 /api/chat 使用;/api/search 永远
  返回原始结果。门控规则:查询含词库中完全不存在的拉丁词 → 拒答;
  bigram/字符两级覆盖率、多个拉丁词命中、或"单一来源专名"才放行。

融合:三路各自排序后用 RRF(k=60,见 RAG评测研究笔记 K41)合成。
 Like 兜底(整句子串)只在三路全空时启用,且视为强证据。
"""
from __future__ import annotations

import hashlib
import math
import re
import sqlite3
import struct
from typing import Any

EMBED_DIM = 384
EMBED_INDEX_VERSION = "2"   # v2: 修复 issue#1 后每个 chunk 独立嵌入;旧库启动时自动重建一次
_EMBED_VERSION_KEY = "retrieval_embed_version"
RRF_K = 60
CONF_THRESHOLD = 0.45       # ≥ 此覆盖率:正常回答
LOW_THRESHOLD = 0.18        # 介于两者之间:低置信回答(带免责声明);低于则硬拒答
LATIN_MULTI = 2             # top1 命中 ≥2 个不同拉丁词即放行
VEC_FLOOR = 0.02            # 向量腿最低余弦
LIKE_MIN_LEN = 4            # LIKE 兜底最小查询长度

# 功能字:虚词/疑问词,不参与覆盖度计算(否则"是什么/多少"会虚增覆盖)
_FUNCTION_CHARS = set("的吗呢吧嘛啊呀哦是的了谁什么怎样如何多少几哪个哪里这些那还都很挺被把")
# 短语停用表:问题里的高频功能双字,不做短语级证据(如"是否通过英语六级"的"通过")
_STOP_BIGRAMS = {"通过", "是否", "进行", "已经", "可以", "有关", "关于", "还是", "这个", "那个", "以及", "或者"}

_LAT = re.compile(r"[a-z0-9][a-z0-9+\-.]*")
_CJK = re.compile(r"[\u4e00-\u9fff]+")

_CHUNK_FIELDS = """
  chunks.id AS chunk_id, chunks.source_id, chunks.chunk_index, chunks.title,
  chunks.page_start, chunks.page_end, chunks.content,
  sources.kind, sources.created_at, sources.parser_engine, sources.page_count
"""


def latin_tokens(text: str) -> list[str]:
    return [t for t in dict.fromkeys(_LAT.findall(text.lower())) if len(t) >= 2]


def cjk_bigrams(text: str) -> list[str]:
    out: list[str] = []
    for run in _CJK.findall(text):
        if len(run) == 1:
            out.append(run)
            continue
        out.extend(run[i:i + 2] for i in range(len(run) - 1))
    return out


def cjk_chars(text: str) -> list[str]:
    seen: list[str] = []
    for run in _CJK.findall(text):
        for ch in run:
            seen.append(ch)
    return seen


# ---------------------------------------------------------------- embedding

def _h(term: str) -> int:
    return int.from_bytes(hashlib.blake2b(term.encode("utf-8"), digest_size=8).digest(), "big")


def embed(text: str) -> list[float]:
    """字符 n-gram 符号哈希嵌入:拉丁词 + CJK 双字/单字,L2 归一。零依赖、确定性。"""
    vec = [0.0] * EMBED_DIM

    def add(term: str, weight: float) -> None:
        hv = _h(term)
        i1, i2 = hv % EMBED_DIM, (hv >> 16) % EMBED_DIM
        s1 = 1.0 if (hv >> 8) & 1 else -1.0
        s2 = 1.0 if (hv >> 9) & 1 else -1.0
        vec[i1] += s1 * weight
        vec[i2] += s2 * weight

    for tok in latin_tokens(text):
        add("w:" + tok, 1.0)
    for run in _CJK.findall(text):
        for i in range(len(run) - 1):
            add("b:" + run[i:i + 2], 1.0)
        for ch in run:
            add("u:" + ch, 0.4)
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


_VEC_STRUCT = struct.Struct(f"<{EMBED_DIM}f")


def pack_vector(vec: list[float]) -> bytes:
    return _VEC_STRUCT.pack(*vec)


def unpack_vector(blob: bytes) -> list[float]:
    return list(_VEC_STRUCT.unpack(blob))


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def chunk_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- indexing

def index_source(conn: sqlite3.Connection, source_id: str) -> None:
    """为一份资料的全部 chunk 补齐 content_hash / bigram 索引 / 向量。幂等。"""
    rows = conn.execute(
        "SELECT id, content, content_hash FROM chunks WHERE source_id = ?", (source_id,)
    ).fetchall()
    for row in rows:
        chunk_id, content, chash = row["id"], row["content"], row["content_hash"]
        if not chash:
            chash = chunk_hash(content)
            conn.execute("UPDATE chunks SET content_hash = ? WHERE id = ?", (chash, chunk_id))
        body = " ".join(cjk_bigrams(content))
        conn.execute("DELETE FROM chunks_bigram WHERE chunk_id = ?", (chunk_id,))
        conn.execute(
            "INSERT INTO chunks_bigram(chunk_id, body) VALUES (?, ?)", (chunk_id, body)
        )
        conn.execute(
            "INSERT OR REPLACE INTO chunk_vectors(chunk_id, dim, vector) VALUES (?, ?, ?)",
            (chunk_id, EMBED_DIM, pack_vector(embed(content))),
        )


def _has_settings_table(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'settings'"
    ).fetchone()
    return row is not None


def backfill_indexes(conn: sqlite3.Connection) -> None:
    """启动时把旧数据补齐到三路索引(幂等,量级小,直接全量检查)。

    若检测到旧版索引(缺少 embed_version 或版本号落后),自动对现有全部文档
    触发一次重建,修复历史库中因旧版 bug 留下的重复 chunk 向量。
    """
    has_settings = _has_settings_table(conn)
    stored_version = ""
    if has_settings:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", (_EMBED_VERSION_KEY,)
        ).fetchone()
        stored_version = row[0] if row else ""

    if stored_version != EMBED_INDEX_VERSION:
        source_rows = conn.execute("SELECT DISTINCT source_id FROM chunks").fetchall()
        for row in source_rows:
            index_source(conn, row["source_id"])
        if has_settings:
            conn.execute(
                "INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
                (_EMBED_VERSION_KEY, EMBED_INDEX_VERSION),
            )
        return

    rows = conn.execute(
        """
        SELECT DISTINCT c.source_id FROM chunks c
        LEFT JOIN chunks_bigram b ON b.chunk_id = c.id
        LEFT JOIN chunk_vectors v ON v.chunk_id = c.id
        WHERE b.chunk_id IS NULL OR v.chunk_id IS NULL
           OR (c.content_hash IS NULL OR c.content_hash = '')
        """
    ).fetchall()
    for row in rows:
        index_source(conn, row["source_id"])


# ---------------------------------------------------------------- search

_SEARCHABLE_CHAR = re.compile(r"[a-z0-9\u4e00-\u9fff]", re.IGNORECASE)


def _fts_query(query: str) -> str:
    """原文 FTS 腿的 MATCH 表达式:拉丁词 + 多字中文段(单字如"的"太泛,剔除)。

    词元一律包双引号成短语:gpt-4、node.js 这类带符号的词不加引号会触发
    FTS5 语法错误,search_chunks 会把整条原文腿静默吞掉。
    """
    lats = [t for t in dict.fromkeys(_LAT.findall(query.lower())) if len(t) >= 2]
    runs = [r for r in dict.fromkeys(_CJK.findall(query)) if len(r) >= 2]
    tokens = (lats + runs)[:12]
    if not tokens:
        stripped = query.strip()
        if not stripped or not _SEARCHABLE_CHAR.search(stripped):
            return ""
        return '"' + stripped.replace('"', '""') + '"'
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in tokens)


def _load_rows(conn: sqlite3.Connection, ids: list[int]) -> dict[int, dict[str, Any]]:
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT {_CHUNK_FIELDS} FROM chunks JOIN sources ON sources.id = chunks.source_id "
        f"WHERE chunks.id IN ({marks}) AND sources.superseded = 0",
        ids,
    ).fetchall()
    return {r["chunk_id"]: dict(r) for r in rows}


def _snippet(content: str, qb: list[str], lats: list[str]) -> str:
    pos = -1
    for b in qb:
        pos = content.find(b)
        if pos >= 0:
            break
    if pos < 0:
        low = content.lower()
        for t in lats:
            pos = low.find(t)
            if pos >= 0:
                break
    if pos < 0:
        return content[:260]
    start = max(0, pos - 60)
    prefix = "…" if start else ""
    return prefix + content[start:start + 420]


def _informative_chars(text: str) -> list[str]:
    out: list[str] = []
    for run in _CJK.findall(text):
        for ch in run:
            if ch not in _FUNCTION_CHARS:
                out.append(ch)
    return list(dict.fromkeys(out))


def _scope_sql(project_id: str, alias: str = "sources") -> tuple[str, tuple[Any, ...]]:
    if not project_id:
        return "", ()
    return f" AND {alias}.id IN (SELECT source_id FROM source_heads WHERE project_id = ?)", (project_id,)


def _chunk_total(conn: sqlite3.Connection, project_id: str = "") -> int:
    scope, scope_params = _scope_sql(project_id, "sources")
    row = conn.execute(
        f"SELECT COUNT(*) FROM chunks JOIN sources ON sources.id = chunks.source_id "
        f"WHERE sources.superseded = 0{scope}",
        scope_params,
    ).fetchone()
    return max(row[0], 1)


def _char_df(conn: sqlite3.Connection, ch: str, project_id: str = "") -> int:
    scope, scope_params = _scope_sql(project_id, "s")
    row = conn.execute(
        f"SELECT COUNT(*) FROM chunks c JOIN sources s ON s.id = c.source_id "
        f"WHERE s.superseded = 0{scope} AND INSTR(c.content, ?) > 0",
        (*scope_params, ch),
    ).fetchone()
    return row[0]


def _char_weights(conn: sqlite3.Connection, query: str, project_id: str = "") -> dict[str, float]:
    """单次扫描计算问题中全部实义字的 IDF 权重,避免 O(N * M) 重复 LIKE 全表扫描。"""
    chars = _informative_chars(query)
    if not chars:
        return {}
    scope, scope_params = _scope_sql(project_id, "s")
    exprs = ", ".join("COALESCE(SUM(INSTR(c.content, ?) > 0), 0)" for _ in chars)
    row = conn.execute(
        f"SELECT COUNT(*), {exprs} FROM chunks c JOIN sources s ON s.id = c.source_id "
        f"WHERE s.superseded = 0{scope}",
        (*chars, *scope_params),
    ).fetchone()
    n = max(row[0] if row else 0, 1)
    return {
        ch: math.log((n + 1) / ((row[idx + 1] if row else 0) + 0.5))
        for idx, ch in enumerate(chars)
    }


def _coverage(
    conn: sqlite3.Connection,
    query: str,
    contents: str | list[str],
    weights: dict[str, float] | None = None,
    project_id: str = "",
) -> float | None:
    """信息字 IDF 加权覆盖率:问题中的实义字有多少(按稀有度加权)落在证据里。

    contents 可以是单个 chunk 或 top3 证据集(联合计算)。
    功能字(是什么/多少/哪)不计入;df=0 的字权重最高——问了一个库里
    完全没有的字,覆盖度会被显著压低。纯拉丁查询返回 None,交给拉丁规则。
    """
    if weights is None:
        weights = _char_weights(conn, query, project_id=project_id)
    if not weights:
        return None
    if isinstance(contents, str):
        contents = [contents]
    joined = "\n".join(contents)
    total = matched = 0.0
    for ch, weight in weights.items():
        total += weight
        if ch in joined:
            matched += weight
    return round(matched / total, 3) if total > 0 else None


def search_chunks(conn: sqlite3.Connection, query: str, limit: int = 8, project_id: str = "") -> list[dict[str, Any]]:
    """三路召回 + RRF 融合。返回附带 confidence_signals 的结果列表。"""
    q = (query or "").strip()
    if not q:
        return []
    scope = ""
    scope_params = ()
    if project_id:
        scope = " AND sources.id IN (SELECT source_id FROM source_heads WHERE project_id = ?)"
        scope_params = (project_id,)
    lats = latin_tokens(q)
    qb = list(dict.fromkeys(cjk_bigrams(q)))[:80]

    candidates: dict[int, dict[str, Any]] = {}
    legs: list[dict[int, float]] = []
    signals: dict[int, dict[str, Any]] = {}

    # 腿 A:原文 FTS(拉丁词/整段),与 M0 相同
    fts_q = _fts_query(q)
    rows = []
    if fts_q:
        try:
            rows = conn.execute(
                f"""
                SELECT {_CHUNK_FIELDS},
                       snippet(chunks_fts, 1, '<mark>', '</mark>', '...', 18) AS snippet,
                       bm25(chunks_fts) AS rank
                FROM chunks_fts
                JOIN chunks ON chunks_fts.rowid = chunks.id
                JOIN sources ON chunks.source_id = sources.id
                WHERE chunks_fts MATCH ? AND sources.superseded = 0{scope}
                ORDER BY rank LIMIT 50
                """,
                (fts_q, *scope_params),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []
    leg_a: dict[int, float] = {}
    for r in rows:
        d = dict(r)
        candidates[d["chunk_id"]] = d
        leg_a[d["chunk_id"]] = -d["rank"]
        signals.setdefault(d["chunk_id"], {})["snippet"] = d.pop("snippet", "")
    legs.append(leg_a)

    # 腿 B:中文双字 FTS
    leg_b: dict[int, float] = {}
    if qb:
        try:
            rows = conn.execute(
                f"""
                SELECT cb.chunk_id, cb.body, bm25(chunks_bigram) AS rank
                FROM chunks_bigram cb
                JOIN chunks ON chunks.id = cb.chunk_id
                JOIN sources ON chunks.source_id = sources.id
                WHERE chunks_bigram MATCH ? AND sources.superseded = 0{scope}
                ORDER BY rank LIMIT 50
                """,
                (" OR ".join(qb), *scope_params),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []
        for r in rows:
            cid = r["chunk_id"]
            leg_b[cid] = -r["rank"]
            if cid in candidates:
                candidates[cid]["_bigram_body"] = r["body"]
            else:
                candidates[cid] = {"_bigram_body": r["body"]}
    legs.append(leg_b)

    # 腿 C:哈希嵌入向量(稀疏非零维点积,与全维余弦数学等价)
    leg_c: dict[int, float] = {}
    qvec = embed(q)
    nz = [(idx, val) for idx, val in enumerate(qvec) if val]
    if nz:
        unpack = _VEC_STRUCT.unpack
        for r in conn.execute(
            f"""
            SELECT cv.chunk_id, cv.vector FROM chunk_vectors cv
            JOIN chunks ON chunks.id = cv.chunk_id
            JOIN sources ON chunks.source_id = sources.id
            WHERE sources.superseded = 0{scope}
            """, scope_params
        ).fetchall():
            vec = unpack(r["vector"])
            sim = sum(vec[idx] * val for idx, val in nz)
            if sim >= VEC_FLOOR:
                leg_c[r["chunk_id"]] = sim
    legs.append(leg_c)

    missing = [cid for cid in dict.fromkeys(list(leg_b) + list(leg_c)) if cid not in candidates or "content" not in candidates[cid]]
    for cid, row in _load_rows(conn, missing).items():
        candidates.setdefault(cid, {}).update(row)

    # RRF 融合
    fused: dict[int, float] = {}
    for leg in legs:
        for pos, (cid, _score) in enumerate(
            sorted(leg.items(), key=lambda kv: kv[1], reverse=True), start=1
        ):
            fused[cid] = fused.get(cid, 0.0) + 1.0 / (RRF_K + pos)
    if not fused and len(q) >= LIKE_MIN_LEN:
        like = f"%{q}%"
        for r in conn.execute(
            f"""
            SELECT {_CHUNK_FIELDS} FROM chunks
            JOIN sources ON chunks.source_id = sources.id
            WHERE sources.superseded = 0{scope} AND (chunks.content LIKE ? OR chunks.title LIKE ?)
            ORDER BY chunks.id DESC LIMIT 3
            """,
            (*scope_params, like, like),
        ).fetchall():
            d = dict(r)
            candidates[d["chunk_id"]] = d
            fused[d["chunk_id"]] = 0.0
            signals.setdefault(d["chunk_id"], {})["source"] = "like_fallback"

    results: list[dict[str, Any]] = []
    ranked = sorted(fused.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    char_weights = _char_weights(conn, q, project_id=project_id) if ranked else {}
    for cid, score in ranked:
        d = candidates.get(cid)
        if not d or "content" not in d:
            continue
        body = d.get("_bigram_body") or " ".join(cjk_bigrams(d["content"]))
        cov = _coverage(conn, q, d["content"], weights=char_weights, project_id=project_id)
        low = d["content"].lower()
        hit_lats = [t for t in lats if t in low]
        sig = signals.get(cid, {})
        d.setdefault("snippet", sig.get("snippet") or _snippet(d["content"], qb, lats))
        d["rank"] = round(score, 6)
        d["confidence_signals"] = {
            "source": sig.get("source", "fused"),
            "coverage": cov,
            "latin_hits": hit_lats,
            "legs": [name for name, leg in (("fts", leg_a), ("bigram", leg_b), ("vector", leg_c)) if cid in leg],
            "vector_cos": round(leg_c[cid], 4) if cid in leg_c else None,
        }
        results.append(d)
    return results


def _informative_bigrams(text: str) -> list[str]:
    """两字均非功能字的滑动双字(短语级证据的最小单位)。"""
    out: list[str] = []
    for run in _CJK.findall(text):
        for i in range(len(run) - 1):
            a, b = run[i], run[i + 1]
            if a in _FUNCTION_CHARS or b in _FUNCTION_CHARS:
                continue
            gram = a + b
            if gram in _STOP_BIGRAMS:
                continue
            out.append(gram)
    return list(dict.fromkeys(out))[:80]


def _latin_df(conn: sqlite3.Connection, token: str, project_id: str = "") -> int:
    scope, scope_params = _scope_sql(project_id, "s")
    like = f"%{token}%"
    row = conn.execute(
        f"""
        SELECT COUNT(DISTINCT s.id) FROM chunks c
        JOIN sources s ON s.id = c.source_id
        WHERE s.superseded = 0{scope} AND (c.content LIKE ? OR c.title LIKE ?)
        """,
        (*scope_params, like, like),
    ).fetchone()
    return row[0] if row else 0


def confidence(
    conn: sqlite3.Connection,
    results: list[dict[str, Any]],
    query: str,
    project_id: str = "",
) -> tuple[str, str]:
    """问答路径的三档置信判定;/api/search 不经过这里。

    返回 ("confident" | "low" | "abstain", reason):
    - confident:证据充分,正常回答
    - low:仅部分相关,回答须带"低置信"免责声明并附引用
    - abstain:硬拒答(空结果 / 查询含库中完全不存在的拉丁词 / 覆盖过低)
    真实语料验证(2026-11-03,简历 PDF)表明单一硬阈值会把"换了措辞的有效
    问题"一并拦掉,因此引入中间档。
    """
    if not results:
        return "abstain", "no_results"
    sig = results[0].get("confidence_signals", {})
    if sig.get("source") == "like_fallback":
        return "confident", "like_exact"
    extra_text = ' '.join(r.get('content', '') for r in results if r.get('item_type') in {'note', 'memory', 'task'}).lower()
    if any(_latin_df(conn, t, project_id=project_id) == 0 and t not in extra_text for t in latin_tokens(query)):
        return "abstain", "unknown_term"
    # 覆盖度按 top3 证据集联合计算:问题的证据往往分散在多个 chunk,
    # 只看 top1 会把"答案不在第一名"的有效问题错杀(真实语料验证结论)。
    # confident 档要求单 chunk 覆盖(证据集中在一条里才足以自信作答);
    # union-3 只用于低置信档——它会被 CSV 表头这类顺带匹配垫高,不能作为自信依据。
    cov_top1 = sig.get("coverage")
    cov3 = _coverage(conn, query, [r.get("content", "") for r in results[:3]], project_id=project_id)
    if cov_top1 is not None and cov_top1 >= CONF_THRESHOLD:
        return "confident", "cjk_coverage"
    if len(sig.get("latin_hits") or []) >= LATIN_MULTI:
        return "confident", "latin_multi"
    if (cov3 is not None and cov3 >= LOW_THRESHOLD) or (cov_top1 is not None and cov_top1 >= LOW_THRESHOLD):
        return "low", "partial_coverage"
    # 短语级证据:问题里任一信息双字真实出现在证据集(如"云深/科技/教育"),
    # 说明存在相关内容,但覆盖率不足 → 低置信档而非硬拒答。
    # IDF 字符覆盖在"问题措辞字"(候选人/间/做)缺席时会被压得过低,
    # 真实语料验证(2026-11-03)确认必须用短语信号兜底。
    joined = "\n".join(r.get("content", "") for r in results[:3])
    if any(gram in joined for gram in _informative_bigrams(query)):
        return "low", "phrase_evidence"
    return "abstain", "low_confidence"
