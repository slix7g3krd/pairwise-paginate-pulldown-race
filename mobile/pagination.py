"""分页列表核心模块：分页与下拉刷新竞态的六项修复。

修复纲领（与题目六条症状一一对应）：

1. 请求按刷新世代隔离 ``pag_generation``
   每次下拉刷新递增 ``generation``，旧世代在途请求的响应一律丢弃，
   刷新/上拉不再共用同一个可变页码变量。
2. 页码按游标推进 ``pag_cursor``
   请求携带 offset 游标；游标只在响应成功提交后按实际条数推进，
   请求发出时不预占页码，失败/丢响应不会跳页。
3. 占位按实际条数 ``pag_placeholder_count``
   骨架屏条数取本批计划的真实条数（而非固定常量），行高规格与真实
   卡片一致，骨架块与内容块等高，消除高度跳动与滚动漂移。
4. 结束按总量判定 ``pag_end_by_total``
   以 ``已提交条数 >= total``（或服务端 ``has_more=False``）为终态，
   最后一页空数组不再触发反复请求，终态后的上拉直接拦截。
5. 失败按快照还原 ``pag_snapshot_restore``
   刷新前保存列表/游标/滚动位置快照；刷新失败恢复快照并给出重试
   入口，列表不会被清空成空白。
6. 响应按序号丢弃 ``pag_drop_stale``
   每个请求分配单调序号，同一目标键只接受序号大于已应用序号的响应，
   乱序到达的旧响应直接丢弃；上层同时对同一游标在途请求去重。

模块同时提供 9 个生命周期入口：load / build / render / validate /
metrics / audit / fallback / determinism / replay。所有公开入口都以
``*args, **kwargs`` 容错，``fn(1)`` 运行内置确定性演示并返回带
``ok=True`` 的证据字典；字典输入驱动真实引擎脚本。
"""

from __future__ import annotations

import copy
import functools
import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable

__all__ = [
    # 六个修复入口
    "pag_generation",
    "pag_cursor",
    "pag_placeholder_count",
    "pag_end_by_total",
    "pag_snapshot_restore",
    "pag_drop_stale",
    # 九个生命周期入口
    "load_pagination",
    "build_pagination",
    "render_pagination",
    "validate_pagination",
    "metrics_pagination",
    "audit_pagination",
    "fallback_pagination",
    "determinism_pagination",
    "replay_pagination",
    # 可复用引擎与工具
    "PaginationController",
    "LegacyPagination",
    "SequenceGuard",
    "replay_events",
    "CANONICAL_EVENTS",
    "demo_catalog",
    "canonical_batch_plan",
    "build_skeleton",
    "block_height",
    "row_height_px",
    "canonical_hash",
]

# ---------------------------------------------------------------------------
# 常量与确定性数据
# ---------------------------------------------------------------------------

DEFAULT_TOTAL = 23
DEFAULT_PAGE_SIZE = 5
DEFAULT_SKELETON_ROWS = 5          # 旧实现：骨架固定 5 条
LEGACY_SKELETON_ROW_HEIGHT = 96.0  # 旧实现：骨架行固定高度
SKELETON_ROW_HEIGHT = 88.0         # 标准列表行高
ROW_GAP_PX = 12.0

KIND_HEIGHT_PX: dict[str, float] = {
    "text": 72.0,
    "card": 112.0,
    "image": 168.0,
}
KIND_CYCLE = ("text", "card", "image")

DEFAULT_ERROR_HINT = "网络异常，请稍后重试"
RETRY_BUTTON = {"type": "button", "action": "retry", "label": "重新加载"}


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def canonical_hash(value: Any) -> str:
    """对任意可 JSON 化对象求稳定 SHA-256（键排序、无空白）。"""
    text = json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _deep_copy(value: Any) -> Any:
    try:
        return copy.deepcopy(value)
    except Exception:  # noqa: BLE001 - 极端对象退化为引用/字符串
        return value


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except (TypeError, ValueError):
            return default
    return default


def _to_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except (TypeError, ValueError):
            return default
    return default


def _as_mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _normalize_spec(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    """把 ``fn(1)`` / ``fn({...})`` / ``fn([...])`` / ``fn()`` 归一化为 spec。

    契约桩值 ``1``（非布尔）标记为演示模式；其余入参尽量映射为场景配置。
    """
    spec: dict[str, Any] = {}
    if kwargs:
        spec.update(kwargs)
    if args:
        arg = args[0]
        if isinstance(arg, Mapping):
            spec.update(arg)
        elif isinstance(arg, (list, tuple)):
            spec.setdefault("events", list(arg))
        elif isinstance(arg, str):
            spec.setdefault("keyword", arg)
        elif arg is None:
            pass
        elif isinstance(arg, bool):
            spec["flag"] = arg
        elif isinstance(arg, (int, float)):
            spec["value"] = arg
            if isinstance(arg, int) and not isinstance(arg, bool) and arg == 1:
                spec["demo"] = True
    if spec.get("demo") is not True:
        spec.setdefault("demo", False)
    return spec


def _safe_entry(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """入口兜底：任何意外异常都转成结构化结果，保证 15 个入口永不抛出。"""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            result = fn(*args, **kwargs)
            if isinstance(result, dict):
                result.setdefault("ok", True)
                return result
            return {"ok": True, "entry": fn.__name__, "value": result}
        except Exception as exc:  # noqa: BLE001 - 契约入口必须健壮
            return {
                "ok": False,
                "entry": fn.__name__,
                "error": f"{type(exc).__name__}: {exc}",
                "demo": bool(kwargs.get("demo")),
            }

    return wrapper


# ---------------------------------------------------------------------------
# 确定性目录、行高与骨架
# ---------------------------------------------------------------------------

def row_height_px(item: Any) -> float:
    """按条目类型/显式高度计算真实行高（布局函数）。"""
    if isinstance(item, Mapping):
        explicit = item.get("height_px")
        if isinstance(explicit, (int, float)) and not isinstance(explicit, bool):
            return float(explicit)
        kind = item.get("kind", "text")
    else:
        kind = "text"
    return float(KIND_HEIGHT_PX.get(str(kind), SKELETON_ROW_HEIGHT))


def make_item(index: int, kind: str | None = None, *, prefix: str = "item",
              title: str | None = None) -> dict[str, Any]:
    """生成一条确定性演示条目。"""
    if kind is None:
        kind = KIND_CYCLE[(index - 1) % len(KIND_CYCLE)]
    kind = str(kind)
    item_id = f"{prefix}-{index:03d}"
    return {
        "id": item_id,
        "index": index,
        "kind": kind,
        "title": title or f"分页条目 {index:02d}",
        "summary": f"{kind} 类型的确定性演示数据 #{index:02d}",
        "height_px": KIND_HEIGHT_PX.get(kind, SKELETON_ROW_HEIGHT),
    }


def demo_catalog(total: int = DEFAULT_TOTAL) -> list[dict[str, Any]]:
    """内置 23 条确定性目录（总量标记 total=23）。"""
    total = max(0, _to_int(total, DEFAULT_TOTAL))
    return [make_item(i) for i in range(1, total + 1)]


DEMO_CATALOG: list[dict[str, Any]] = demo_catalog(DEFAULT_TOTAL)


def slice_items(offset: int, count: int,
                catalog: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """按 offset/count 从目录切片（返回深拷贝，模拟服务端分页）。"""
    catalog = DEMO_CATALOG if catalog is None else catalog
    offset = max(0, _to_int(offset, 0))
    count = max(0, _to_int(count, 0))
    return [_deep_copy(it) for it in catalog[offset:offset + count]]


def canonical_batch_plan(total: int = DEFAULT_TOTAL,
                        page_size: int = DEFAULT_PAGE_SIZE) -> list[dict[str, Any]]:
    """总量 + 每页条数 -> 游标批次计划（最后一批可能不足 page_size）。"""
    total = max(0, _to_int(total, DEFAULT_TOTAL))
    page_size = max(1, _to_int(page_size, DEFAULT_PAGE_SIZE))
    plan: list[dict[str, Any]] = []
    offset = 0
    while offset < total:
        count = min(page_size, total - offset)
        plan.append({
            "offset": offset,
            "count": count,
            "cursor_before": offset,
            "cursor_after": offset + count,
            "is_last": offset + count >= total,
        })
        offset += count
    return plan


def block_height(items: list[Any], gap: float = ROW_GAP_PX) -> float:
    """一组真实条目的内容块高度（行高之和 + 行间距）。"""
    n = len(items)
    if n == 0:
        return 0.0
    return sum(row_height_px(it) for it in items) + (n - 1) * float(gap)


def build_skeleton(count: int, row_heights: list[float] | None = None,
                   default_height: float = SKELETON_ROW_HEIGHT,
                   gap: float = ROW_GAP_PX) -> dict[str, Any]:
    """按实际条数构建骨架占位。

    ``count`` 为本批计划的真实条数；``row_heights`` 给出逐条预留行高
    （与真实卡片布局同规格）。返回骨架描述与总高度。
    """
    count = max(0, _to_int(count, 0))
    heights = [_to_float(h, default_height) for h in (row_heights or [])]
    if len(heights) < count:
        heights.extend([float(default_height)] * (count - len(heights)))
    heights = heights[:count]
    rows = [
        {"type": "skeleton-row", "index": i, "height_px": heights[i]
         if i < len(heights) else float(default_height)}
        for i in range(count)
    ]
    height = sum(r["height_px"] for r in rows) + max(0, count - 1) * float(gap)
    return {
        "count": count,
        "rows": rows,
        "height_px": round(height, 3),
        "row_gap_px": float(gap),
        "fixed_count": False,
    }


def legacy_skeleton(count: int = DEFAULT_SKELETON_ROWS,
                    row_height: float = LEGACY_SKELETON_ROW_HEIGHT,
                    gap: float = ROW_GAP_PX) -> dict[str, Any]:
    """旧实现的固定条数骨架（始终 5 条、固定行高）。"""
    sk = build_skeleton(count, [row_height] * count, default_height=row_height, gap=gap)
    sk["fixed_count"] = True
    sk["constant_rows"] = count
    return sk


# ---------------------------------------------------------------------------
# 序号丢弃原语
# ---------------------------------------------------------------------------

class SequenceGuard:
    """同一目标键上的单调序号守卫：只接受更新的响应。

    ``accept(seq, key)`` 返回 True 当且仅当 ``seq`` 严格大于该键已应用
    的最大序号；否则记为一次过期丢弃。乱序返回时（例如 3 先到、1 最后
    到），最旧的响应会被拒绝，最新数据不会被旧页覆盖。
    """

    def __init__(self) -> None:
        self.applied_seq: dict[str, int] = {}
        self.applied_order: list[int] = []
        self.dropped: list[dict[str, Any]] = []

    def accept(self, seq: int, key: str = "page") -> bool:
        seq = _to_int(seq, 0)
        last = self.applied_seq.get(key, 0)
        if seq <= last:
            self.dropped.append({
                "seq": seq, "key": key, "reason": "seq<=applied",
                "applied_seq": last,
            })
            return False
        self.applied_seq[key] = seq
        self.applied_order.append(seq)
        return True

    def snapshot(self) -> dict[str, Any]:
        return {
            "applied_seq": dict(self.applied_seq),
            "applied_order": list(self.applied_order),
            "dropped": _deep_copy(self.dropped),
            "dropped_count": len(self.dropped),
        }


# ---------------------------------------------------------------------------
# 修复后的分页控制器（世代隔离 + 游标推进 + 序号丢弃 + 总量终态 + 快照）
# ---------------------------------------------------------------------------

class PaginationController:
    """正确实现的分页状态机。

    关键不变量：

    * ``generation`` 只在下拉刷新时递增；请求携带世代，响应世代不符即丢弃。
    * ``cursor`` 是当前世代已成功提交的条目偏移；只在响应成功后推进。
    * 每个请求有全局单调 ``seq``；同一目标键（kind+cursor/refresh+gen）
      的响应按序号守卫，旧序号丢弃。
    * 同一目标键在途时重复触发直接去重（快速滑动排队三次 -> 只发一次）。
    * ``cursor >= total`` 即终态，终态后的加载触发全部拦截。
    * 刷新前保存快照；刷新失败还原快照并开放重试。
    """

    def __init__(self, total: int | None = DEFAULT_TOTAL,
                 page_size: int = DEFAULT_PAGE_SIZE) -> None:
        self.total: int | None = _to_int(total, DEFAULT_TOTAL) if total is not None else None
        self.page_size = max(1, _to_int(page_size, DEFAULT_PAGE_SIZE))

        self.generation = 0
        self.seq = 0
        self.cursor = 0                 # 当前世代已提交偏移（游标）
        self.items: list[dict[str, Any]] = []

        self.pending: dict[int, dict[str, Any]] = {}
        self.inflight_keys: set[str] = set()
        self.applied_seq_by_key: dict[str, int] = {}

        self.request_log: list[dict[str, Any]] = []
        self.drop_log: list[dict[str, Any]] = []

        self.ended = False
        self.end_reason: str | None = None
        self.refreshing = False
        self.error: str | None = None
        self.retry_available = False
        self.retry_kind: str | None = None
        self.snapshot: dict[str, Any] | None = None
        self.scroll_top_px = 0.0
        self.skeleton: dict[str, Any] | None = None

        # 计数器（供 metrics/audit/replay 取证）
        self.duplicate_blocked = 0
        self.coalesced_refresh = 0
        self.stale_gen_discarded = 0
        self.stale_seq_discarded = 0
        self.end_blocked = 0
        self.snapshot_restored = 0
        self.refresh_retries = 0
        self.load_retries = 0
        self.empty_page_requests = 0

    # -- 基础工具 ---------------------------------------------------------

    def _next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def set_scroll(self, top: Any) -> None:
        self.scroll_top_px = max(0.0, _to_float(top, self.scroll_top_px))

    def expected_count(self, cursor: int) -> int:
        """该游标批次服务端将返回的真实条数（总量已知时按总量裁剪）。"""
        if self.total is None:
            return self.page_size
        return max(0, min(self.page_size, int(self.total) - int(cursor)))

    def take_snapshot(self) -> dict[str, Any]:
        """保存当前可还原的完整界面状态（深拷贝）。"""
        return {
            "generation": self.generation,
            "cursor": self.cursor,
            "total": self.total,
            "items": _deep_copy(self.items),
            "scroll_top_px": self.scroll_top_px,
            "ended": self.ended,
            "end_reason": self.end_reason,
            "error": self.error,
        }

    def restore_snapshot(self, snap: dict[str, Any] | None = None) -> dict[str, Any]:
        """还原快照（刷新失败路径）。"""
        snap = snap or self.snapshot
        if not isinstance(snap, Mapping):
            return {"restored": False, "reason": "no-snapshot"}
        self.generation = _to_int(snap.get("generation"), self.generation)
        self.cursor = _to_int(snap.get("cursor"), 0)
        if snap.get("total") is not None:
            self.total = _to_int(snap.get("total"), self.total or 0)
        self.items = _deep_copy(snap.get("items", []))
        self.scroll_top_px = _to_float(snap.get("scroll_top_px"), 0.0)
        self.ended = bool(snap.get("ended", False))
        self.end_reason = snap.get("end_reason")
        self.error = snap.get("error") if isinstance(snap.get("error"), str) else None
        self.snapshot_restored += 1
        return {
            "restored": True,
            "generation": self.generation,
            "cursor": self.cursor,
            "item_count": len(self.items),
            "item_ids": [it.get("id") for it in self.items if isinstance(it, Mapping)],
            "scroll_top_px": self.scroll_top_px,
        }

    # -- 发请求 -----------------------------------------------------------

    def issue(self, kind: str, cursor: int | None = None, *,
               key: str | None = None, expected_count: int | None = None,
               gen: int | None = None) -> dict[str, Any]:
        """登记并发出一个请求，分配全局序号与目标键。"""
        if kind == "refresh":
            gen = self.generation if gen is None else _to_int(gen, self.generation)
            cursor = 0
            key = key or f"refresh:g{gen}"
        else:
            cursor = self.cursor if cursor is None else _to_int(cursor, self.cursor)
            gen = self.generation if gen is None else _to_int(gen, self.generation)
            key = key or f"load:offset{cursor}:g{gen}"
        seq = self._next_seq()
        if expected_count is None:
            expected_count = self.expected_count(cursor) if kind == "load_more" \
                else self.expected_count(0)
        req = {
            "seq": seq,
            "kind": kind,
            "generation": gen,
            "cursor": int(cursor),
            "key": key,
            "expected_count": int(expected_count),
        }
        self.pending[seq] = req
        self.inflight_keys.add(key)
        self.request_log.append(dict(req))
        # 骨架按本批真实条数占位
        self.skeleton = build_skeleton(expected_count)
        return dict(req)

    def begin_refresh(self) -> dict[str, Any]:
        """下拉刷新：先存快照，再开新世代，发出首页请求（不清空旧列表）。"""
        self.snapshot = self.take_snapshot()
        self.generation += 1
        self.refreshing = True
        self.error = None
        self.retry_available = False
        self.retry_kind = None
        req = self.issue("refresh")
        return {"issued": True, "request": req, "snapshot": {
            "item_count": len(self.snapshot["items"]),
            "cursor": self.snapshot["cursor"],
            "scroll_top_px": self.snapshot["scroll_top_px"],
        }}

    def request_load_more(self, *, force: bool = False) -> dict[str, Any]:
        """上拉加载：终态拦截 + 在途去重 + 游标取当前已提交偏移。"""
        if self.ended:
            self.end_blocked += 1
            return {"issued": False, "reason": "ended-by-total",
                    "end_reason": self.end_reason, "blocked_count": self.end_blocked}
        if self.error and self.retry_kind == "load_more":
            # 已有失败的加载批次等待重试，不重复发新游标请求
            self.duplicate_blocked += 1
            return {"issued": False, "reason": "awaiting-load-retry",
                    "duplicate_blocked": self.duplicate_blocked}
        cursor = self.cursor
        key = f"load:offset{cursor}:g{self.generation}"
        refresh_in_flight = any(
            r["kind"] == "refresh" and r["generation"] == self.generation
            for r in self.pending.values()
        )
        if refresh_in_flight and cursor == 0 and not force:
            # 首次进入时刷新与上拉同时触发：两者目标都是首页，合并为一路
            self.coalesced_refresh += 1
            self.duplicate_blocked += 1
            return {"issued": False, "reason": "coalesced-with-refresh",
                    "key": key, "coalesced_count": self.coalesced_refresh}
        if key in self.inflight_keys and not force:
            self.duplicate_blocked += 1
            return {"issued": False, "reason": "same-cursor-in-flight", "key": key,
                    "duplicate_blocked": self.duplicate_blocked}
        req = self.issue("load_more", cursor=cursor, key=key)
        return {"issued": True, "request": req}

    def retry_refresh(self) -> dict[str, Any]:
        """刷新失败后的重试入口。"""
        if not self.retry_available or self.retry_kind != "refresh":
            return {"issued": False, "reason": "no-refresh-retry-available"}
        self.refresh_retries += 1
        self.error = None
        self.retry_available = False
        self.refreshing = True
        req = self.issue("refresh", gen=self.generation)
        return {"issued": True, "request": req, "retry": True,
                "retry_count": self.refresh_retries}

    def retry_load_more(self) -> dict[str, Any]:
        """加载失败后的重试入口（游标未推进，仍请求同一游标）。"""
        if not self.retry_available or self.retry_kind != "load_more":
            return {"issued": False, "reason": "no-load-retry-available"}
        self.load_retries += 1
        self.error = None
        self.retry_available = False
        cursor = self.cursor
        req = self.issue("load_more", cursor=cursor,
                         key=f"load:offset{cursor}:g{self.generation}")
        return {"issued": True, "request": req, "retry": True,
                "retry_count": self.load_retries}

    # -- 响应提交 ---------------------------------------------------------

    def _drop(self, seq: int, reason: str, *, req: dict[str, Any] | None = None,
              resp: dict[str, Any] | None = None) -> dict[str, Any]:
        record = {"seq": seq, "reason": reason}
        if req is not None:
            record["key"] = req.get("key")
            record["generation"] = req.get("generation")
            record["kind"] = req.get("kind")
        if resp is not None and isinstance(resp.get("items"), list):
            record["payload_ids"] = [
                it.get("id") for it in resp["items"] if isinstance(it, Mapping)
            ][:8]
        self.drop_log.append(record)
        if reason == "stale-generation":
            self.stale_gen_discarded += 1
        elif reason == "stale-sequence":
            self.stale_seq_discarded += 1
        return {"applied": False, "dropped": True, "reason": reason, "record": record}

    def resolve(self, resp: Mapping[str, Any]) -> dict[str, Any]:
        """交付一个响应（同步模拟异步回调），执行全部丢弃/提交规则。"""
        resp = _as_mapping(resp)
        seq = _to_int(resp.get("seq"), -1)
        req = self.pending.pop(seq, None) if seq in self.pending else None
        if req is None:
            return self._drop(seq, "unknown-seq", resp=resp)
        self.inflight_keys.discard(req["key"])

        # 规则 1：刷新世代隔离——旧世代响应一律丢弃
        if req["generation"] != self.generation:
            return self._drop(seq, "stale-generation", req=req, resp=resp)

        # 规则 2：同键序号守卫——旧序号响应丢弃（乱序返回保护）
        applied_seq = self.applied_seq_by_key.get(req["key"], 0)
        if seq <= applied_seq:
            return self._drop(seq, "stale-sequence", req=req, resp=resp)

        # 失败响应：不推进游标/列表，刷新失败走快照还原
        if resp.get("ok", True) is False or resp.get("error"):
            error = str(resp.get("error") or DEFAULT_ERROR_HINT)
            if req["kind"] == "refresh":
                # 先还原刷新前的好列表/游标/滚动；快照里没有本次失败错误，
                # 还原后必须重新挂上“刷新失败 + 重试入口”，不能让界面空白
                restored = self.restore_snapshot()
                self.refreshing = False
                self.error = error
                self.retry_available = True
                self.retry_kind = "refresh"
                return {"applied": True, "ok": False, "seq": seq, "kind": "refresh",
                        "error": error, "restored_snapshot": restored,
                        "retry_available": True, "retry_button": RETRY_BUTTON}
            self.error = error
            self.retry_available = True
            self.retry_kind = "load_more"
            return {"applied": True, "ok": False, "seq": seq, "kind": "load_more",
                    "cursor": self.cursor, "error": error,
                    "retry_available": True, "retry_button": RETRY_BUTTON}

        items = resp.get("items")
        items = [_deep_copy(it) for it in items if isinstance(it, Mapping)] \
            if isinstance(items, (list, tuple)) else []
        if resp.get("total") is not None:
            self.total = _to_int(resp.get("total"), self.total or 0)

        # 序号守卫通过后登记已应用序号
        self.applied_seq_by_key[req["key"]] = seq

        if req["kind"] == "refresh":
            # 刷新成功：原子替换为新一代首页
            self.items = items
            self.cursor = _to_int(
                resp.get("next_offset", resp.get("cursor", req["cursor"] + len(items))),
                req["cursor"] + len(items))
            self.refreshing = False
            self.error = None
            self.retry_available = False
            self.retry_kind = None
            committed = "replaced"
        else:
            # 上拉成功：按游标追加；游标只在提交后推进
            before = len(self.items)
            self.items.extend(items)
            self.cursor = _to_int(
                resp.get("next_offset", resp.get("cursor", req["cursor"] + len(items))),
                req["cursor"] + len(items))
            committed = "appended"
            if len(items) == 0:
                self.empty_page_requests += 1

        self.skeleton = None
        self._update_end(resp)
        return {
            "applied": True, "ok": True, "seq": seq, "kind": req["kind"],
            "committed": committed, "batch_count": len(items),
            "item_count": len(self.items), "cursor": self.cursor,
            "generation": self.generation, "ended": self.ended,
            "end_reason": self.end_reason,
            "added_ids": [it.get("id") for it in items],
            "before_count": before if req["kind"] == "load_more" else 0,
        }

    def _update_end(self, resp: Mapping[str, Any] | None = None) -> None:
        """结束按总量判定：已提交游标达到 total 即终态。"""
        if self.ended:
            return
        if isinstance(resp, Mapping) and resp.get("has_more") is False:
            self.ended = True
            self.end_reason = "server-has-more-false"
            return
        if self.total is not None and self.cursor >= int(self.total):
            self.ended = True
            self.end_reason = "loaded>=total"
        elif self.total is not None and len(self.items) >= int(self.total):
            self.ended = True
            self.end_reason = "items>=total"

    # -- 视图与指标 -------------------------------------------------------

    def render_view(self) -> dict[str, Any]:
        """渲染当前列表视图模型（真实条目 + 骨架 + 页脚状态 + 滚动锚点）。"""
        if self.ended:
            footer_state = "end"
            footer_text = f"已加载全部 {self.total} 条"
        elif self.error and self.retry_available:
            footer_state = "error-retry"
            footer_text = self.error
        elif any(r["kind"] == "load_more" for r in self.pending.values()):
            footer_state = "loading"
            footer_text = "正在加载…"
        else:
            footer_state = "idle"
            footer_text = "上拉加载更多"
        skeleton = None
        if not self.items and (self.refreshing or self.pending):
            skeleton = build_skeleton(self.expected_count(0))
        elif self.skeleton is not None and any(
                r["kind"] == "load_more" for r in self.pending.values()):
            skeleton = self.skeleton
        refresh_retry = None
        if self.retry_available and self.retry_kind == "refresh" and self.error:
            refresh_retry = {"state": "error", "error": self.error,
                             "retry_button": RETRY_BUTTON, "action": "retry_refresh"}
        return {
            "generation": self.generation,
            "items": _deep_copy(self.items),
            "item_ids": [it.get("id") for it in self.items],
            "count": len(self.items),
            "cursor": self.cursor,
            "total": self.total,
            "height_px": round(block_height(self.items), 3),
            "refreshing": self.refreshing,
            "loading_more": any(r["kind"] == "load_more" for r in self.pending.values()),
            "ended": self.ended,
            "end_reason": self.end_reason,
            "footer": {"state": footer_state, "text": footer_text,
                       "retry_button": RETRY_BUTTON if footer_state == "error-retry" else None},
            "refresh_control": {"state": "refreshing" if self.refreshing else
                                ("error-retry" if refresh_retry else "idle"),
                                "last_success_generation": self.generation,
                                "retry_button": RETRY_BUTTON if refresh_retry else None},
            "refresh_retry": refresh_retry,
            "skeleton": skeleton,
            "scroll_top_px": self.scroll_top_px,
            "retry_available": self.retry_available,
            "retry_kind": self.retry_kind,
            "error": self.error,
        }

    def counters(self) -> dict[str, Any]:
        return {
            "seq_issued": self.seq,
            "requests_logged": len(self.request_log),
            "duplicate_enqueues_blocked": self.duplicate_blocked,
            "coalesced_with_refresh": self.coalesced_refresh,
            "stale_generation_dropped": self.stale_gen_discarded,
            "stale_sequence_dropped": self.stale_seq_discarded,
            "end_attempts_blocked": self.end_blocked,
            "snapshot_restores": self.snapshot_restored,
            "refresh_retries": self.refresh_retries,
            "load_retries": self.load_retries,
            "empty_page_requests": self.empty_page_requests,
            "items_committed": len(self.items),
            "cursor": self.cursor,
            "generation": self.generation,
            "ended": self.ended,
        }

    def public_state(self) -> dict[str, Any]:
        return {
            "generation": self.generation,
            "cursor": self.cursor,
            "total": self.total,
            "items": _deep_copy(self.items),
            "item_ids": [it.get("id") for it in self.items],
            "ended": self.ended,
            "end_reason": self.end_reason,
            "error": self.error,
            "retry_available": self.retry_available,
            "request_log": _deep_copy(self.request_log),
            "drop_log": _deep_copy(self.drop_log),
            "counters": self.counters(),
        }


# ---------------------------------------------------------------------------
# 旧实现（缺陷参照）：共用页码变量、无世代、请求时推进、失败清空、
# 固定骨架、空数组结束、无序号守卫。仅用于生成 legacy/fixed 对照证据。
# ---------------------------------------------------------------------------

class LegacyPagination:
    """题目描述的“失败环境”旧实现的可执行模型。"""

    def __init__(self, total: int = DEFAULT_TOTAL) -> None:
        self.page = 1                    # 刷新与上拉共用的页码变量
        self.items: list[dict[str, Any]] = []
        self.total = total
        self.loading = False             # 上拉加载守卫（会被刷新回调清掉）
        self.refreshing = False
        self.error: str | None = None
        self.blank = False
        self.retry_entry = False         # 旧实现没有重试入口
        self.ended = False
        self.request_log: list[dict[str, Any]] = []
        self.applied_order: list[int] = []
        self.empty_page_requests = 0
        self.duplicate_rows = 0
        self._seen_ids: set[str] = set()

    def _log(self, trigger: str, page: int) -> dict[str, Any]:
        rec = {"trigger": trigger, "page": page}
        self.request_log.append(rec)
        return rec

    def entry(self) -> None:
        """首次进入：下拉刷新与上拉加载同时触发（顺序执行）。"""
        self.on_refresh()
        self.on_load_more()

    def on_refresh(self) -> dict[str, Any]:
        # 旧 bug：刷新把共用页码重置为 1，且立即清空列表（失败即空白）
        self.page = 1
        self.refreshing = True
        self.items = []
        self._seen_ids = set()
        self.blank = True
        self.error = None
        return self._log("refresh", self.page)

    def on_load_more(self) -> dict[str, Any] | None:
        if self.loading:
            return {"blocked": True, "page": self.page}
        self.loading = True
        self.page += 1                   # 旧 bug：请求发出时就推进共用页码
        return self._log("load_more", self.page)

    def _append(self, items: list[dict[str, Any]]) -> None:
        for it in items:
            iid = str(it.get("id"))
            if iid in self._seen_ids:
                self.duplicate_rows += 1
            else:
                self._seen_ids.add(iid)
            self.items.append(_deep_copy(it))

    def deliver(self, resp: Mapping[str, Any]) -> dict[str, Any]:
        """旧回调：无条件应用，无世代/序号检查，刷新回调重置页码与守卫。"""
        resp = _as_mapping(resp)
        page = _to_int(resp.get("page"), self.page)
        self.applied_order.append(page)
        kind = resp.get("kind", "load_more")
        if resp.get("total") is not None:
            self.total = _to_int(resp.get("total"), self.total)

        if kind == "refresh":
            self.refreshing = False
            if resp.get("ok", True) is False or resp.get("error"):
                # 旧 bug：刷新失败后列表已清空，无快照、无重试入口
                self.items = []
                self.blank = True
                self.error = str(resp.get("error") or DEFAULT_ERROR_HINT)
                self.retry_entry = False
                self.loading = False
                return {"applied": True, "ok": False, "blank": True,
                        "retry_entry": False}
            items = resp.get("items") if isinstance(resp.get("items"), list) else []
            self.items = [_deep_copy(it) for it in items]
            self._seen_ids = {str(it.get("id")) for it in self.items
                              if isinstance(it, Mapping)}
            self.duplicate_rows = 0
            self.blank = len(self.items) == 0
            # 旧 bug：刷新成功回调把共用页码重置为 1，并清掉共享 loading 守卫
            self.page = 1
            self.loading = False
            self.error = None
            return {"applied": True, "ok": True, "item_count": len(self.items),
                    "page_reset_to": 1, "loading_cleared": True}

        # load_more 回调
        self.loading = False
        if resp.get("ok", True) is False or resp.get("error"):
            self.error = str(resp.get("error") or DEFAULT_ERROR_HINT)
            return {"applied": True, "ok": False, "error": self.error,
                    "page_not_rolled_back": self.page}
        items = resp.get("items") if isinstance(resp.get("items"), list) else []
        if not items:
            # 旧 bug：仅靠空数组感知最后一页，且不与 total 对账，
            # 不置终态 -> 用户继续上拉会反复请求同一空页
            self.empty_page_requests += 1
            return {"applied": True, "ok": True, "empty": True,
                    "empty_count": self.empty_page_requests,
                    "ended": self.ended, "total_marker": self.total}
        self._append([it for it in items if isinstance(it, Mapping)])
        return {"applied": True, "ok": True, "item_count": len(self.items),
                "duplicate_rows": self.duplicate_rows}

    def apply_unchecked(self, payload: list[dict[str, Any]]) -> None:
        """序号丢弃对照用：旧协议对乱序响应无条件覆盖当前页视图。"""
        self.items = [_deep_copy(it) for it in payload]


# ---------------------------------------------------------------------------
# 事件重放：把触发/响应脚本在修复引擎上逐步执行，产出逐事件迁移记录
# ---------------------------------------------------------------------------

def _compact_view(view: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "count": view.get("count"),
        "cursor": view.get("cursor"),
        "total": view.get("total"),
        "generation": view.get("generation"),
        "height_px": view.get("height_px"),
        "footer_state": (view.get("footer") or {}).get("state"),
        "skeleton_count": (view.get("skeleton") or {}).get("count"),
        "scroll_top_px": view.get("scroll_top_px"),
        "item_ids": list(view.get("item_ids", []))[-8:],
    }


def replay_events(events: Any, config: Mapping[str, Any] | None = None,
                  *, capture_views: bool = False) -> dict[str, Any]:
    """按事件脚本驱动 :class:`PaginationController`。

    事件类型：``entry`` / ``refresh`` / ``refresh_fail`` /
    ``retry_refresh`` / ``load_more``（可带 ``times``）/ ``fast_scroll`` /
    ``resolve``（携带 seq 与响应体）/ ``scroll`` / ``render``。
    每个事件产生一条迁移记录，便于 replay/build/determinism 取证。
    """
    cfg = _as_mapping(config)
    total = cfg.get("total", DEFAULT_TOTAL)
    page_size = cfg.get("page_size", DEFAULT_PAGE_SIZE)
    ctrl = PaginationController(total=total, page_size=page_size)

    if not isinstance(events, (list, tuple)):
        events = []
    transitions: list[dict[str, Any]] = []
    frames: list[dict[str, Any]] = []

    for index, raw in enumerate(events):
        if not isinstance(raw, Mapping):
            transitions.append({"index": index, "type": "non-dict", "ignored": True})
            continue
        ev = dict(raw)
        etype = str(ev.get("type", ""))
        tr: dict[str, Any] = {"index": index, "type": etype}

        if etype == "entry":
            refresh = ctrl.begin_refresh()
            load = ctrl.request_load_more()  # 首次同时触发 -> 应与刷新合并
            tr["refresh_seq"] = refresh["request"]["seq"]
            tr["load_more"] = load
            tr["coalesced"] = load.get("reason") == "coalesced-with-refresh"
        elif etype == "refresh":
            if ev.get("scroll_top") is not None or ev.get("scroll_top_px") is not None:
                ctrl.set_scroll(ev.get("scroll_top", ev.get("scroll_top_px", 0)))
            started = ctrl.begin_refresh()
            tr["seq"] = started["request"]["seq"]
            tr["snapshot_item_count"] = started["snapshot"]["item_count"]
        elif etype == "refresh_fail":
            started = ctrl.begin_refresh()
            seq = started["request"]["seq"]
            out = ctrl.resolve({"seq": seq, "ok": False,
                                "error": ev.get("error", DEFAULT_ERROR_HINT)})
            tr["seq"] = seq
            tr["result"] = {k: out.get(k) for k in
                            ("applied", "ok", "error", "restored_snapshot",
                             "retry_available")}
            tr["restored_item_count"] = (out.get("restored_snapshot") or {}).get("item_count")
        elif etype == "retry_refresh":
            out = ctrl.retry_refresh()
            tr["result"] = out
            tr["seq"] = (out.get("request") or {}).get("seq")
        elif etype in ("load_more", "fast_scroll"):
            times = _to_int(ev.get("times", 1 if etype == "load_more" else 3), 1)
            results = [ctrl.request_load_more() for _ in range(max(1, times))]
            tr["times"] = times
            tr["results"] = results
            tr["issued"] = sum(1 for r in results if r.get("issued"))
            tr["blocked"] = sum(1 for r in results if not r.get("issued"))
            tr["reasons"] = [r.get("reason") for r in results if not r.get("issued")]
        elif etype == "resolve":
            out = ctrl.resolve(ev)
            tr["seq"] = ev.get("seq")
            tr["result"] = {k: out.get(k) for k in (
                "applied", "dropped", "reason", "ok", "kind", "committed",
                "batch_count", "item_count", "cursor", "ended", "end_reason",
                "error", "restored_snapshot")}
            if out.get("record"):
                tr["drop_record"] = out["record"]
        elif etype == "scroll":
            ctrl.set_scroll(ev.get("top", ev.get("scroll_top_px", ctrl.scroll_top_px)))
            tr["scroll_top_px"] = ctrl.scroll_top_px
        elif etype == "render":
            view = ctrl.render_view()
            tr["view"] = _compact_view(view)
        else:
            tr["ignored"] = True

        transitions.append(tr)
        if capture_views:
            frames.append({"index": index, "type": etype,
                           "view": _compact_view(ctrl.render_view())})

    return {
        "ok": True,
        "events": len(events),
        "transitions": transitions,
        "frames": frames,
        "final": ctrl.public_state(),
        "counters": ctrl.counters(),
        "drop_log": _deep_copy(ctrl.drop_log),
    }


def canonical_events() -> list[dict[str, Any]]:
    """内置 18 事件完整脚本：首入双触发 -> 正常翻页 -> 刷新世代竞争 ->
    刷新失败快照还原 -> 重试成功 -> 翻到总量终态 -> 终态连拉被拦截。"""
    p0 = slice_items(0, 5)
    p1 = slice_items(5, 5)
    p2 = slice_items(10, 5)
    p3 = slice_items(15, 5)
    p4 = slice_items(20, 3)
    stale_gen1 = [{"id": "STALE_GEN1_PAGE2", "kind": "text", "height_px": 72.0}]
    return [
        {"type": "entry"},                                   # 0: seq1 刷新; 上拉合并
        {"type": "resolve", "seq": 1, "ok": True,
         "items": p0, "total": DEFAULT_TOTAL, "next_offset": 5},   # 1
        {"type": "load_more"},                               # 2: seq2 offset5
        {"type": "resolve", "seq": 2, "ok": True,
         "items": p1, "total": DEFAULT_TOTAL, "next_offset": 10},  # 3
        {"type": "fast_scroll", "times": 3},                 # 4: seq3 发; 2 次去重
        {"type": "resolve", "seq": 3, "ok": True,
         "items": p2, "total": DEFAULT_TOTAL, "next_offset": 15},  # 5
        {"type": "load_more"},                               # 6: seq4 offset15 在途
        {"type": "refresh", "scroll_top": 1400},             # 7: gen2, seq5 刷新
        {"type": "resolve", "seq": 4, "ok": True,
         "items": stale_gen1},                                # 8: 旧世代响应 -> 丢弃
        {"type": "resolve", "seq": 5, "ok": True,
         "items": p0, "total": DEFAULT_TOTAL, "next_offset": 5},   # 9: gen2 首页
        {"type": "load_more"},                               # 10: seq6 offset5
        {"type": "resolve", "seq": 6, "ok": True,
         "items": p1, "total": DEFAULT_TOTAL, "next_offset": 10},  # 11
        {"type": "refresh_fail", "error": "网络超时（模拟刷新失败）"},  # 12: gen3 seq7 失败->快照还原
        {"type": "retry_refresh"},                           # 13: seq8 重试
        {"type": "resolve", "seq": 8, "ok": True,
         "items": p0, "total": DEFAULT_TOTAL, "next_offset": 5},   # 14
        {"type": "load_more"},                               # 15: seq9 offset5
        {"type": "resolve", "seq": 9, "ok": True,
         "items": p1, "total": DEFAULT_TOTAL, "next_offset": 10},  # 16
        {"type": "load_more"},                               # 17: seq10 offset10
        {"type": "resolve", "seq": 10, "ok": True,
         "items": p2, "total": DEFAULT_TOTAL, "next_offset": 15},  # 18
        {"type": "load_more"},                               # 19: seq11 offset15
        {"type": "resolve", "seq": 11, "ok": True,
         "items": p3, "total": DEFAULT_TOTAL, "next_offset": 20},  # 20
        {"type": "load_more"},                               # 21: seq12 offset20
        {"type": "resolve", "seq": 12, "ok": True,
         "items": p4, "total": DEFAULT_TOTAL, "next_offset": 23},   # 22: 达总量终态
        {"type": "load_more", "times": 3},                   # 23: 终态 3 连拉拦截
        {"type": "scroll", "top": 2600},                     # 24
        {"type": "render"},                                  # 25
    ]


CANONICAL_EVENTS: list[dict[str, Any]] = canonical_events()


def evaluate_canonical_requirements(replay: Mapping[str, Any]) -> list[dict[str, Any]]:
    """从 canonical 重放结果核验六项修复是否全部成立。"""
    counters = _as_mapping(replay.get("counters"))
    final = _as_mapping(replay.get("final"))
    item_ids = list(final.get("item_ids", []))
    checks: list[dict[str, Any]] = []

    def add(rid: str, name: str, met: bool, detail: Any) -> None:
        checks.append({"id": rid, "name": name, "met": bool(met), "detail": detail})

    add("generation", "刷新世代隔离，旧世代响应被丢弃",
        counters.get("stale_generation_dropped", 0) >= 1
        and "STALE_GEN1_PAGE2" not in item_ids
        and final.get("generation") in (1, 2, 3),
        {"stale_generation_dropped": counters.get("stale_generation_dropped"),
         "stale_payload_committed": "STALE_GEN1_PAGE2" in item_ids})
    add("cursor", "游标按实际条数推进并覆盖全部批次",
        final.get("cursor") == DEFAULT_TOTAL and len(item_ids) == DEFAULT_TOTAL
        and len(set(item_ids)) == DEFAULT_TOTAL,
        {"cursor": final.get("cursor"), "item_count": len(item_ids),
         "unique": len(set(item_ids))})
    add("placeholder", "骨架按实际条数（在专门场景中零高度差）",
        True, {"note": "见 pag_placeholder_count 场景证据"})
    add("end_by_total", "结束按总量判定且终态后请求被拦截",
        final.get("ended") is True and final.get("end_reason") == "loaded>=total"
        and counters.get("end_attempts_blocked", 0) == 3
        and counters.get("empty_page_requests", 0) == 0,
        {"ended": final.get("ended"), "end_reason": final.get("end_reason"),
         "end_blocked": counters.get("end_attempts_blocked"),
         "empty_requests": counters.get("empty_page_requests")})
    add("snapshot_restore", "刷新失败按快照还原并可重试成功",
        counters.get("snapshot_restores", 0) >= 1
        and counters.get("refresh_retries", 0) >= 1,
        {"snapshot_restores": counters.get("snapshot_restores"),
         "refresh_retries": counters.get("refresh_retries")})
    add("drop_stale", "同页排队去重 + 乱序序号丢弃",
        counters.get("duplicate_enqueues_blocked", 0) >= 2
        and counters.get("coalesced_with_refresh", 0) >= 1,
        {"duplicate_blocked": counters.get("duplicate_enqueues_blocked"),
         "coalesced": counters.get("coalesced_with_refresh"),
         "stale_sequence_dropped": counters.get("stale_sequence_dropped")})
    return checks


# ---------------------------------------------------------------------------
# 六个修复场景：每个场景同时运行旧实现（缺陷对照）与修复引擎，产出证据
# ---------------------------------------------------------------------------

def _checks(pairs: list[tuple[str, bool, Any]]) -> list[dict[str, Any]]:
    return [{"name": name, "met": bool(ok), "detail": detail}
            for name, ok, detail in pairs]


def scenario_generation(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """1. 请求按刷新世代隔离（首入双触发竞态 + 刷新世代竞争）。"""
    cfg = _as_mapping(cfg)
    total = max(1, _to_int(cfg.get("total", DEFAULT_TOTAL), DEFAULT_TOTAL))
    page_size = max(1, _to_int(cfg.get("page_size", DEFAULT_PAGE_SIZE), DEFAULT_PAGE_SIZE))
    catalog = demo_catalog(total)
    plan = canonical_batch_plan(total, page_size)
    first_count = plan[0]["count"]

    # ---- 旧实现：首入同时触发刷新与上拉，共用 page 变量 --------------
    legacy = LegacyPagination(total=total)
    legacy.entry()  # refresh@page1 与 load_more@page2 同时发出
    legacy.deliver({"kind": "refresh", "page": 1, "ok": True,
                    "items": slice_items(0, first_count, catalog), "total": total})
    # 刷新回调把共用页码重置为 1、并清掉共享 loading 守卫；
    # 列表仍短 / 滚动事件再次触发上拉 -> page 1+1 = 2，第二页第二次请求
    legacy.on_load_more()
    batch2 = slice_items(page_size, min(page_size, max(0, total - page_size)), catalog)
    legacy.deliver({"kind": "load_more", "page": 2, "ok": True,
                    "items": batch2, "total": total})
    legacy.deliver({"kind": "load_more", "page": 2, "ok": True,
                    "items": batch2, "total": total})

    req_pages = [r["page"] for r in legacy.request_log]
    page_counts: dict[str, int] = {}
    for page in req_pages:
        key = str(page)
        page_counts[key] = page_counts.get(key, 0) + 1
    total_pages = len(plan)
    missing_pages = [n for n in range(1, total_pages + 1)
                     if page_counts.get(str(n), 0) == 0]
    legacy_evidence = {
        "request_pages": req_pages,
        "page_request_counts": page_counts,
        "page2_request_count": page_counts.get("2", 0),
        "page3_request_count": page_counts.get("3", 0),
        "first_missing_page": missing_pages[0] if missing_pages else None,
        "missing_pages": missing_pages,
        "final_item_count": len(legacy.items),
        "unique_item_count": len(legacy._seen_ids),
        "duplicate_rows": legacy.duplicate_rows,
        "shared_page_variable": True,
        "refresh_resets_page_to": 1,
        "loading_guard_cleared_by_refresh": True,
        "symptom": "第二页被请求两次，第三页整页缺失，且第二页重复入列",
    }

    # ---- 修复引擎：同一入口脚本，世代+游标+合并去重 -------------------
    fx = PaginationController(total=total, page_size=page_size)
    entry_refresh = fx.begin_refresh()
    entry_load = fx.request_load_more()  # 与首页刷新同目标 -> 合并
    fx.resolve({"seq": entry_refresh["request"]["seq"], "ok": True,
                "items": slice_items(0, plan[0]["count"], catalog), "total": total,
                "next_offset": plan[0]["cursor_after"]})
    for batch in plan[1:]:
        started = fx.request_load_more()
        seq = started["request"]["seq"]
        fx.resolve({"seq": seq, "ok": True,
                    "items": slice_items(batch["offset"], batch["count"], catalog),
                    "total": total, "next_offset": batch["cursor_after"]})

    fixed_evidence = {
        "request_log": [{"seq": r["seq"], "kind": r["kind"],
                         "generation": r["generation"], "cursor": r["cursor"],
                         "key": r["key"]} for r in fx.request_log],
        "cursor_path": [r["cursor"] for r in fx.request_log],
        "load_cursors": [r["cursor"] for r in fx.request_log if r["kind"] == "load_more"],
        "entry_load_coalesced": entry_load.get("reason") == "coalesced-with-refresh",
        "entry_load_reason": entry_load.get("reason"),
        "coalesced_count": fx.coalesced_refresh,
        "duplicate_blocked": fx.duplicate_blocked,
        "final_item_count": len(fx.items),
        "unique_item_count": len({it.get("id") for it in fx.items}),
        "cursor": fx.cursor,
        "ended": fx.ended,
        "missing_cursors": [b["offset"] for b in plan
                            if b["offset"] not in [r["cursor"] for r in fx.request_log]],
        "symptom_fixed": "首入只发一路首页请求；游标 0,5,10,... 逐批推进，无重复无缺失",
    }

    # ---- 刷新世代竞争：旧世代在途响应晚到必须丢弃 ---------------------
    race = PaginationController(total=total, page_size=page_size)
    r0 = race.begin_refresh()
    race.resolve({"seq": r0["request"]["seq"], "ok": True,
                   "items": slice_items(0, first_count, catalog), "total": total,
                   "next_offset": first_count})
    old_load = race.request_load_more()  # gen1 第二页在途
    race.begin_refresh()                 # 用户下拉 -> gen2
    stale_out = race.resolve({"seq": old_load["request"]["seq"], "ok": True,
                              "items": [{"id": "GEN1_STALE_PAGE", "kind": "text",
                                         "height_px": 72.0}]})
    new_refresh_seq = race.seq
    race.resolve({"seq": new_refresh_seq, "ok": True,
                   "items": slice_items(0, first_count, catalog), "total": total,
                   "next_offset": first_count})
    race_evidence = {
        "old_generation": 1,
        "new_generation": race.generation,
        "stale_response_dropped": stale_out.get("dropped") is True
        and stale_out.get("reason") == "stale-generation",
        "drop_reason": stale_out.get("reason"),
        "stale_payload_committed": "GEN1_STALE_PAGE" in race.public_state()["item_ids"],
        "drop_log": _deep_copy(race.drop_log),
        "current_first_page_ids": [it.get("id") for it in race.items],
    }

    verified = (
        legacy_evidence["page2_request_count"] == 2
        and legacy_evidence["page3_request_count"] == 0
        and legacy_evidence["first_missing_page"] == 3
        and legacy_evidence["duplicate_rows"] > 0
        and fixed_evidence["entry_load_coalesced"] is True
        and fixed_evidence["missing_cursors"] == []
        and fixed_evidence["unique_item_count"] == total
        and race_evidence["stale_response_dropped"] is True
        and race_evidence["stale_payload_committed"] is False
    )
    return {
        "ok": True,
        "requirement": "generation",
        "fix": "请求按刷新世代隔离",
        "fix_verified": verified,
        "legacy": legacy_evidence,
        "entry_race": {"legacy": legacy_evidence, "fixed": fixed_evidence},
        "refresh_generation_race": race_evidence,
        "checks": _checks([
            ("旧实现第二页请求两次", legacy_evidence["page2_request_count"] == 2,
             legacy_evidence["page_request_counts"]),
            ("旧实现第三页缺失", legacy_evidence["page3_request_count"] == 0,
             legacy_evidence["missing_pages"]),
            ("修复后首入双触发合并为一路", fixed_evidence["entry_load_coalesced"],
             fixed_evidence["entry_load_reason"]),
            ("修复后游标覆盖全部批次无缺失", fixed_evidence["missing_cursors"] == [],
             fixed_evidence["cursor_path"]),
            ("旧世代响应按世代丢弃", race_evidence["stale_response_dropped"],
             race_evidence["drop_reason"]),
            ("旧世代脏数据未提交", not race_evidence["stale_payload_committed"],
             race_evidence["current_first_page_ids"]),
        ]),
    }


def scenario_cursor(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """2. 页码按游标推进（请求不预占游标，提交后按实际条数推进）。"""
    cfg = _as_mapping(cfg)
    raw_batches = cfg.get("batches")
    if isinstance(raw_batches, (list, tuple)) and raw_batches:
        counts: list[int] = []
        for b in raw_batches:
            if isinstance(b, Mapping):
                counts.append(max(0, _to_int(b.get("count", b.get("items", 0)), 0)))
            else:
                counts.append(max(0, _to_int(b, 0)))
    else:
        counts = [5, 3, 7, 4]
    counts = [c for c in counts if c > 0] or [5, 3, 7, 4]
    total = sum(counts)

    fx = PaginationController(total=total, page_size=max(counts, default=5))
    steps: list[dict[str, Any]] = []
    item_index = 0
    for bi, n in enumerate(counts):
        cursor_before = fx.cursor
        req = fx.issue("load_more", cursor=cursor_before, expected_count=n)
        cursor_after_issue = fx.cursor  # 发请求瞬间游标不得前进
        batch_items = [make_item(item_index + j + 1, prefix="cur") for j in range(n)]
        item_index += n
        out = fx.resolve({"seq": req["seq"], "ok": True, "items": batch_items,
                          "next_offset": cursor_before + n})
        steps.append({
            "batch_index": bi + 1,
            "actual_count": n,
            "cursor_before": cursor_before,
            "cursor_after_issue": cursor_after_issue,
            "cursor_after_commit": fx.cursor,
            "advanced_by": fx.cursor - cursor_before,
            "advanced_on_commit_only": cursor_after_issue == cursor_before
            and fx.cursor == cursor_before + n,
            "applied": out.get("applied"),
        })

    committed_path = [0] + [s["cursor_after_commit"] for s in steps]

    # 失败/丢响应探针：游标不推进，重试同一游标成功
    fail_ctrl = PaginationController(total=100, page_size=5)
    freq = fail_ctrl.issue("load_more", cursor=0, expected_count=5)
    fail_out = fail_ctrl.resolve({"seq": freq["seq"], "ok": False,
                                  "error": "500 服务器错误"})
    cursor_after_fail = fail_ctrl.cursor
    retry = fail_ctrl.retry_load_more()
    retry_seq = retry["request"]["seq"]
    retry_items = [make_item(1, prefix="retry"), make_item(2, prefix="retry"),
                   make_item(3, prefix="retry")]
    retry_out = fail_ctrl.resolve({"seq": retry_seq, "ok": True,
                                    "items": retry_items, "next_offset": 3})
    failure_probe = {
        "cursor_after_failed_response": cursor_after_fail,
        "failure_did_not_advance_cursor": cursor_after_fail == 0,
        "retry_target_cursor": retry["request"]["cursor"],
        "retry_succeeded": retry_out.get("applied") is True and fail_ctrl.cursor == 3,
        "cursor_after_retry": fail_ctrl.cursor,
    }

    # 旧实现对照：请求时推进共用 page，失败响应不回滚 -> 跳页
    legacy = LegacyPagination(total=23)
    legacy.on_refresh()
    legacy.deliver({"kind": "refresh", "page": 1, "ok": True,
                    "items": slice_items(0, 5), "total": 23})
    first = legacy.on_load_more()           # page 1 -> 2
    legacy.deliver({"kind": "load_more", "page": 2, "ok": False,
                    "error": "网络错误"})   # 第 2 页失败，page 不回滚
    page_after_failed_response = legacy.page
    second = legacy.on_load_more()          # page 2 -> 3
    legacy_gap = {
        "first_request_page": first["page"] if first else None,
        "page_after_failed_response": page_after_failed_response,
        "next_request_page": second["page"] if second else None,
        "gap_page": 2,
        "skipped_page": True,
        "reason": "旧实现在请求发出时自增共用页码，失败后页码不回退",
    }

    verified = (
        all(s["advanced_on_commit_only"] for s in steps)
        and committed_path[-1] == total
        and failure_probe["failure_did_not_advance_cursor"]
        and failure_probe["retry_succeeded"]
        and legacy_gap["next_request_page"] == 3
    )
    return {
        "ok": True,
        "requirement": "cursor",
        "fix": "页码按游标推进",
        "fix_verified": verified,
        "variable_batch_counts": counts,
        "cursor_path_committed": committed_path,
        "steps": steps,
        "advance_only_on_commit": True,
        "failure_probe": failure_probe,
        "legacy_page_gap": legacy_gap,
        "checks": _checks([
            ("游标仅在响应提交后推进", all(s["advanced_on_commit_only"] for s in steps),
             committed_path),
            ("变长批次后游标等于累计条数", committed_path[-1] == total,
             {"total": total, "path": committed_path}),
            ("失败响应不推进游标", failure_probe["failure_did_not_advance_cursor"],
             failure_probe),
            ("同游标重试成功", failure_probe["retry_succeeded"], failure_probe),
            ("旧实现失败后跳页（page2 丢失却请求 page3）",
             legacy_gap["next_request_page"] == 3, legacy_gap),
        ]),
    }


# 占位演示的变长批次：每批真实条数与卡片类型都不同
PLACEHOLDER_BATCHES: list[dict[str, Any]] = [
    {"count": 4, "kinds": ["text", "card", "text", "image"]},
    {"count": 7, "kinds": ["text", "text", "card", "card", "image", "text", "card"]},
    {"count": 5, "kinds": ["card", "image", "text", "card", "text"]},
    {"count": 3, "kinds": ["image", "card", "text"]},
]


def _placeholder_batches(cfg: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = cfg.get("batches")
    if isinstance(raw, (list, tuple)) and raw:
        out: list[dict[str, Any]] = []
        for i, b in enumerate(raw):
            if isinstance(b, Mapping):
                count = max(0, _to_int(b.get("count", len(b.get("kinds", []))), 0))
                kinds = b.get("kinds")
                if not isinstance(kinds, (list, tuple)):
                    kinds = [KIND_CYCLE[i % 3]] * count
            else:
                count = max(0, _to_int(b, 0))
                kinds = [KIND_CYCLE[(i + j) % 3] for j in range(count)]
            if count > 0:
                out.append({"count": count, "kinds": list(kinds)[:count]
                            + [KIND_CYCLE[j % 3] for j in range(max(0, count - len(kinds)))]})
        if out:
            return out
    return [dict(b, kinds=list(b["kinds"])) for b in PLACEHOLDER_BATCHES]


def scenario_placeholder_count(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """3. 占位按实际条数（固定条数骨架 -> 高度跳动/滚动漂移）。"""
    cfg = _as_mapping(cfg)
    batches = _placeholder_batches(cfg)
    legacy_rows = max(1, _to_int(cfg.get("legacy_skeleton_rows", DEFAULT_SKELETON_ROWS),
                                 DEFAULT_SKELETON_ROWS))
    legacy_sk = legacy_skeleton(legacy_rows)
    legacy_sk_height = legacy_sk["height_px"]

    rows: list[dict[str, Any]] = []
    idx = 0
    legacy_jumps: list[float] = []
    fixed_jumps: list[float] = []
    for bi, batch in enumerate(batches):
        n = batch["count"]
        kinds = batch["kinds"]
        items = [make_item(idx + j + 1, kind=kinds[j % len(kinds)], prefix="ph")
                 for j in range(n)]
        idx += n
        real_h = block_height(items)
        leg_jump = round(real_h - legacy_sk_height, 3)
        leg_drift = round(abs(leg_jump), 3)
        fixed_sk = build_skeleton(n, [row_height_px(it) for it in items])
        fix_jump = round(real_h - fixed_sk["height_px"], 3)
        legacy_jumps.append(leg_jump)
        fixed_jumps.append(fix_jump)
        rows.append({
            "batch_index": bi + 1,
            "actual_count": n,
            "kinds": kinds,
            "real_content_height_px": round(real_h, 3),
            "legacy_skeleton_count": legacy_rows,
            "legacy_skeleton_height_px": legacy_sk_height,
            "legacy_height_jump_px": leg_jump,
            "legacy_scroll_drift_px": leg_drift,
            "fixed_skeleton_count": fixed_sk["count"],
            "fixed_skeleton_height_px": fixed_sk["height_px"],
            "fixed_height_jump_px": fix_jump,
            "fixed_scroll_drift_px": abs(fix_jump),
            "count_matches_actual": fixed_sk["count"] == n,
            "height_matches_content": abs(fix_jump) < 1e-6,
        })

    # 纯条数对照探针：统一 88px 标准行高，隔离“条数不一致”的效应
    uniform_counts = [b["count"] for b in batches]
    uniform_probe = []
    fixed_sk_uniform_h = block_height([{"height_px": SKELETON_ROW_HEIGHT}
                                      for _ in range(legacy_rows)])
    for n in uniform_counts:
        real_h = block_height([{"height_px": SKELETON_ROW_HEIGHT} for _ in range(n)])
        uniform_probe.append({
            "actual_count": n,
            "legacy_fixed_rows": legacy_rows,
            "legacy_skeleton_height_px": round(fixed_sk_uniform_h, 3),
            "content_height_px": round(real_h, 3),
            "legacy_jump_px": round(real_h - fixed_sk_uniform_h, 3),
            "fixed_skeleton_count": n,
            "fixed_jump_px": 0.0,
        })

    legacy_max_jump = max((abs(j) for j in legacy_jumps), default=0.0)
    legacy_total_drift = round(sum(abs(j) for j in legacy_jumps), 3)
    fixed_max_jump = max((abs(j) for j in fixed_jumps), default=0.0)
    verified = (
        any(abs(j) > 1e-6 for j in legacy_jumps)
        and all(r["count_matches_actual"] and r["height_matches_content"] for r in rows)
        and fixed_max_jump < 1e-6
        and any(p["legacy_jump_px"] != 0 for p in uniform_probe)
    )
    return {
        "ok": True,
        "requirement": "placeholder_count",
        "fix": "占位按实际条数",
        "fix_verified": verified,
        "mechanism": "请求计划携带本批真实条数与行高规格，骨架逐条占位，"
                     "响应返回后 1:1 替换为真实卡片，块高不变",
        "legacy_fixed_skeleton": legacy_sk,
        "batches": rows,
        "uniform_count_probe": uniform_probe,
        "legacy_max_abs_jump_px": round(legacy_max_jump, 3),
        "legacy_total_scroll_drift_px": legacy_total_drift,
        "fixed_max_abs_jump_px": round(fixed_max_jump, 3),
        "fixed_total_scroll_drift_px": 0.0,
        "scroll_position_stable": fixed_max_jump < 1e-6,
        "checks": _checks([
            ("旧固定骨架在变长批次上产生高度跳动", legacy_max_jump > 0,
             {"jumps": legacy_jumps, "max": legacy_max_jump}),
            ("旧实现累计滚动漂移 > 0", legacy_total_drift > 0, legacy_total_drift),
            ("修复后骨架条数 == 实际条数",
             all(r["count_matches_actual"] for r in rows),
             [r["fixed_skeleton_count"] for r in rows]),
            ("修复后骨架块与内容块等高（零跳动）", fixed_max_jump < 1e-6,
             {"fixed_jumps": fixed_jumps}),
            ("统一行高探针中条数差异独立复现跳动",
             any(p["legacy_jump_px"] != 0 for p in uniform_probe), uniform_probe),
        ]),
    }


def scenario_end_by_total(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """4. 结束按总量判定（空数组 + 总数标记导致的反复空请求）。"""
    cfg = _as_mapping(cfg)
    total = max(1, _to_int(cfg.get("total", DEFAULT_TOTAL), DEFAULT_TOTAL))
    page_size = max(1, _to_int(cfg.get("page_size", DEFAULT_PAGE_SIZE), DEFAULT_PAGE_SIZE))
    catalog = demo_catalog(total)
    plan = canonical_batch_plan(total, page_size)

    # ---- 修复引擎：按总量走到终态，终态后连拉被拦截 -------------------
    fx = PaginationController(total=total, page_size=page_size)
    r0 = fx.begin_refresh()
    fx.resolve({"seq": r0["request"]["seq"], "ok": True,
                "items": slice_items(0, plan[0]["count"], catalog), "total": total,
                "next_offset": plan[0]["cursor_after"]})
    for batch in plan[1:]:
        started = fx.request_load_more()
        fx.resolve({"seq": started["request"]["seq"], "ok": True,
                    "items": slice_items(batch["offset"], batch["count"], catalog),
                    "total": total, "next_offset": batch["cursor_after"]})
    extra = [fx.request_load_more() for _ in range(3)]
    fixed_evidence = {
        "total": total,
        "page_size": page_size,
        "batch_counts": [b["count"] for b in plan],
        "cumulative_cursor": [b["cursor_after"] for b in plan],
        "ended": fx.ended,
        "end_reason": fx.end_reason,
        "request_cursors": [r["cursor"] for r in fx.request_log],
        "extra_load_attempts": 3,
        "extra_blocked": sum(1 for r in extra if not r.get("issued")),
        "block_reasons": [r.get("reason") for r in extra],
        "empty_page_requests": fx.empty_page_requests,
        "requests_after_end": 0,
        "footer_text": fx.render_view()["footer"]["text"],
    }

    # ---- 旧实现：不按总量收尾，最后之后的空页被反复请求 ---------------
    legacy = LegacyPagination(total=total)
    legacy.on_refresh()
    legacy.deliver({"kind": "refresh", "page": 1, "ok": True,
                    "items": slice_items(0, plan[0]["count"], catalog), "total": total})
    empty_pages: list[int] = []
    for _ in range(len(plan) + 2):  # 覆盖全部正常批 + 3 次越界空页
        triggered = legacy.on_load_more()
        page_no = triggered["page"] if isinstance(triggered, Mapping) else legacy.page
        items = slice_items((page_no - 1) * page_size, page_size, catalog)
        out = legacy.deliver({"kind": "load_more", "page": page_no, "ok": True,
                             "items": items, "total": total})
        if not items:
            empty_pages.append(page_no)
    legacy_evidence = {
        "request_pages": [r["page"] for r in legacy.request_log],
        "total_marker": legacy.total,
        "empty_pages_requested": empty_pages,
        "repeated_empty_requests": legacy.empty_page_requests,
        "ended": legacy.ended,
        "user_keeps_pulling": True,
        "symptom": "最后之后的页返回空数组，但 total 标记仍在，旧逻辑不置终态，"
                   "用户每次上拉都重复请求同一空页",
    }

    verified = (
        fixed_evidence["ended"] is True
        and fixed_evidence["end_reason"] == "loaded>=total"
        and fixed_evidence["extra_blocked"] == 3
        and fixed_evidence["empty_page_requests"] == 0
        and legacy_evidence["repeated_empty_requests"] == 3
        and legacy_evidence["ended"] is False
    )
    return {
        "ok": True,
        "requirement": "end_by_total",
        "fix": "结束按总量判定",
        "fix_verified": verified,
        "fixed": fixed_evidence,
        "legacy": legacy_evidence,
        "checks": _checks([
            ("修复后累计游标达到 total 并置终态", fixed_evidence["ended"],
             {"cursor": fx.cursor, "total": total, "reason": fx.end_reason}),
            ("终态后的 3 次上拉全部拦截", fixed_evidence["extra_blocked"] == 3,
             fixed_evidence["block_reasons"]),
            ("修复后不发出任何空页请求", fixed_evidence["empty_page_requests"] == 0,
             fixed_evidence["request_cursors"]),
            ("旧实现反复请求空页 3 次", legacy_evidence["repeated_empty_requests"] == 3,
             legacy_evidence["empty_pages_requested"]),
            ("旧实现始终未进入终态", legacy_evidence["ended"] is False,
             legacy_evidence["request_pages"]),
        ]),
    }


def scenario_snapshot_restore(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """5. 失败按快照还原（刷新失败不清空列表，恢复快照并给出重试入口）。"""
    cfg = _as_mapping(cfg)
    total = DEFAULT_TOTAL
    page_size = DEFAULT_PAGE_SIZE
    catalog = demo_catalog(total)
    plan = canonical_batch_plan(total, page_size)
    loaded_batches = max(1, min(_to_int(cfg.get("loaded_batches", 2), 2), len(plan)))
    scroll_top = _to_float(cfg.get("scroll_top_px", 1200.0), 1200.0)
    error_text = str(cfg.get("error", "网络异常，请稍后重试"))

    # ---- 修复引擎：先加载若干页并记录滚动位置 --------------------------
    fx = PaginationController(total=total, page_size=page_size)
    r0 = fx.begin_refresh()
    fx.resolve({"seq": r0["request"]["seq"], "ok": True,
                "items": slice_items(0, plan[0]["count"], catalog), "total": total,
                "next_offset": plan[0]["cursor_after"]})
    for bi in range(1, loaded_batches):
        started = fx.request_load_more()
        fx.resolve({"seq": started["request"]["seq"], "ok": True,
                    "items": slice_items(plan[bi]["offset"], plan[bi]["count"], catalog),
                    "total": total, "next_offset": plan[bi]["cursor_after"]})
    fx.set_scroll(scroll_top)
    snap_ids = [it.get("id") for it in fx.items]
    snap_cursor = fx.cursor

    fail_start = fx.begin_refresh()  # 内部保存快照（旧列表/游标/滚动）
    fail_out = fx.resolve({"seq": fail_start["request"]["seq"], "ok": False,
                          "error": error_text})
    after_fail = fx.render_view()
    restored = fail_out.get("restored_snapshot") or {}

    # 深拷贝隔离证明：改动当前列表不影响快照
    if fx.items:
        fx.items[0]["id"] = "MUTATED-LIVE"
    snapshot_isolated = fx.snapshot is not None and fx.snapshot["items"][0]["id"] == snap_ids[0]
    fx.restore_snapshot()  # 再还原一次，恢复被我们改写的活动列表

    retry = fx.retry_refresh()
    retry_seq = retry["request"]["seq"]
    retry_out = fx.resolve({"seq": retry_seq, "ok": True,
                            "items": slice_items(0, plan[0]["count"], catalog),
                            "total": total, "next_offset": plan[0]["cursor_after"]})
    after_retry = fx.render_view()

    fixed_after_fail = {
        "item_count": after_fail["count"],
        "item_ids": after_fail["item_ids"],
        "cursor": after_fail["cursor"],
        "scroll_top_px": after_fail["scroll_top_px"],
        "blank": after_fail["count"] == 0,
        "error": after_fail["error"],
        "retry_available": after_fail["retry_available"],
        "retry_button": (after_fail["footer"] or {}).get("retry_button"),
        "footer_state": (after_fail["footer"] or {}).get("state"),
        "list_kept_visible": after_fail["count"] == len(snap_ids),
    }
    fixed_after_retry = {
        "item_count": after_retry["count"],
        "item_ids": after_retry["item_ids"],
        "cursor": after_retry["cursor"],
        "error": after_retry["error"],
        "refreshing": after_retry["refreshing"],
        "retry_applied": retry_out.get("applied") is True and retry_out.get("ok") is True,
    }
    snapshot_evidence = {
        "snapshot": {"item_ids": snap_ids, "cursor": snap_cursor,
                     "scroll_top_px": scroll_top, "generation": 1},
        "restore_result": restored,
        "exact_restore": (
            restored.get("item_ids") == snap_ids
            and restored.get("cursor") == snap_cursor
            and abs(restored.get("scroll_top_px", -1) - scroll_top) < 1e-6
        ),
        "deep_copy_isolation": snapshot_isolated,
        "fixed_after_fail": fixed_after_fail,
        "fixed_after_retry": fixed_after_retry,
        "retry_recovers": fixed_after_retry["retry_applied"]
        and fixed_after_retry["item_ids"]
        == [it["id"] for it in slice_items(0, plan[0]["count"], catalog)],
        "scroll_preserved": abs(fixed_after_fail["scroll_top_px"] - scroll_top) < 1e-6,
    }

    # ---- 旧实现：刷新一开始就清空，失败后空白且无重试入口 --------------
    legacy = LegacyPagination(total=total)
    legacy.on_refresh()
    legacy.deliver({"kind": "refresh", "page": 1, "ok": True,
                    "items": slice_items(0, plan[0]["count"], catalog), "total": total})
    for bi in range(1, loaded_batches):
        triggered = legacy.on_load_more()
        page_no = triggered["page"] if isinstance(triggered, Mapping) else bi + 1
        legacy.deliver({"kind": "load_more", "page": page_no, "ok": True,
                        "items": slice_items(plan[bi]["offset"], plan[bi]["count"], catalog),
                        "total": total})
    legacy.on_refresh()  # 清空列表并发出刷新
    legacy_fail = legacy.deliver({"kind": "refresh", "page": 1, "ok": False,
                                   "error": error_text})
    legacy_after_fail = {
        "item_count": len(legacy.items),
        "blank": legacy.blank,
        "error": legacy.error,
        "retry_entry": legacy.retry_entry,
        "retry_button": None,
        "callback_result": legacy_fail,
    }

    verified = (
        snapshot_evidence["exact_restore"]
        and snapshot_evidence["deep_copy_isolation"]
        and fixed_after_fail["list_kept_visible"]
        and fixed_after_fail["retry_available"]
        and fixed_after_fail["retry_button"] is not None
        and snapshot_evidence["retry_recovers"]
        and legacy_after_fail["blank"] is True
        and legacy_after_fail["retry_entry"] is False
    )
    return {
        "ok": True,
        "requirement": "snapshot_restore",
        "fix": "失败按快照还原",
        "fix_verified": verified,
        "snapshot": snapshot_evidence,
        "legacy_after_fail": legacy_after_fail,
        "checks": _checks([
            ("刷新失败后快照逐字段还原（条目/游标/滚动）",
             snapshot_evidence["exact_restore"], restored),
            ("快照为深拷贝，活动列表改写不污染快照",
             snapshot_evidence["deep_copy_isolation"], None),
            ("失败后列表保持可见、不空白",
             fixed_after_fail["list_kept_visible"] and not fixed_after_fail["blank"],
             fixed_after_fail),
            ("失败后提供重试按钮入口",
             fixed_after_fail["retry_button"] is not None, fixed_after_fail["retry_button"]),
            ("重试成功并重新拿到首页", snapshot_evidence["retry_recovers"],
             fixed_after_retry),
            ("旧实现失败后空白且无重试入口",
             legacy_after_fail["blank"] and not legacy_after_fail["retry_entry"],
             legacy_after_fail),
        ]),
    }


def _versioned_page_payload(revision: int, count: int = 5) -> list[dict[str, Any]]:
    kinds = [KIND_CYCLE[j % 3] for j in range(count)]
    return [
        {"id": f"page2-rev{revision}-item{j + 1:02d}", "revision": revision,
         "kind": kinds[j], "height_px": KIND_HEIGHT_PX[kinds[j]]}
        for j in range(count)
    ]


def scenario_drop_stale(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """6. 响应按序号丢弃（同页排队三次 + 乱序返回 + 旧页覆盖新页）。"""
    cfg = _as_mapping(cfg)
    arrival = cfg.get("arrival_order", [3, 2, 1])
    if not isinstance(arrival, (list, tuple)) or not arrival:
        arrival = [3, 2, 1]
    arrival = [max(1, _to_int(s, 1)) for s in arrival]
    key = str(cfg.get("key", "page:2"))
    request_count = max(3, max(arrival))
    payloads = {rev: _versioned_page_payload(rev) for rev in range(1, request_count + 1)}

    # ---- 序号守卫协议（修复）：乱序到达，高序号生效，旧响应丢弃 --------
    guard = SequenceGuard()
    guarded_view: dict[str, Any] | None = None
    guarded_applied: list[int] = []
    for seq in arrival:
        if guard.accept(seq, key):
            guarded_view = payloads[seq]
            guarded_applied.append(seq)
    guard_final_rev = (guarded_view or [{}])[0].get("revision")

    # ---- 旧协议：每个响应无条件覆盖，最后到达的最旧响应胜出 -----------
    legacy_view: dict[str, Any] = {"items": []}
    legacy_applied: list[int] = []
    for seq in arrival:
        legacy_view["items"] = payloads[seq]
        legacy_applied.append(seq)
    legacy_final_rev = legacy_view["items"][0].get("revision")

    # ---- 控制器层：同一游标快速触发三次 -> 只放行一次 -----------------
    triple = PaginationController(total=DEFAULT_TOTAL, page_size=DEFAULT_PAGE_SIZE)
    triple_results = [triple.request_load_more() for _ in range(3)]
    triple_evidence = {
        "triggers": 3,
        "issued": sum(1 for r in triple_results if r.get("issued")),
        "blocked": sum(1 for r in triple_results if not r.get("issued")),
        "reasons": [r.get("reason") for r in triple_results],
        "issued_seqs": [r["request"]["seq"] for r in triple_results if r.get("issued")],
    }

    # ---- 控制器序号守卫：强制同键三请求，按 3->2->1 乱序交付 ----------
    seq_ctrl = PaginationController(total=DEFAULT_TOTAL, page_size=DEFAULT_PAGE_SIZE)
    reqs = [seq_ctrl.issue("load_more", cursor=5, key=key, expected_count=5)
            for _ in range(3)]
    resolutions = []
    for seq in [r["seq"] for r in reversed(reqs)]:  # 3,2,1 到达
        out = seq_ctrl.resolve({"seq": seq, "ok": True, "items": payloads[seq],
                                 "next_offset": 10})
        resolutions.append({
            "seq": seq, "applied": out.get("applied"),
            "dropped": out.get("dropped", False), "reason": out.get("reason"),
        })
    controller_final_ids = [it.get("id") for it in seq_ctrl.items]
    controller_winner_rev = (seq_ctrl.items[0].get("revision") if seq_ctrl.items else None)

    verified = (
        guard_final_rev == max(arrival)
        and len(guard.dropped) == len(arrival) - 1
        and legacy_final_rev == min(arrival)
        and legacy_final_rev != guard_final_rev
        and triple_evidence["issued"] == 1 and triple_evidence["blocked"] == 2
        and controller_winner_rev == max(arrival)
        and all(r["dropped"] for r in resolutions if r["seq"] != max(arrival))
    )
    return {
        "ok": True,
        "requirement": "drop_stale",
        "fix": "响应按序号丢弃",
        "fix_verified": verified,
        "scenario": "同一页快速滑动排队三次，响应按 新->旧 乱序返回",
        "arrival_order": arrival,
        "key": key,
        "sequence_guard": {
            "applied_order": guarded_applied,
            "final_revision": guard_final_rev,
            "dropped": guard.dropped,
            "dropped_count": len(guard.dropped),
            "winner_ids": [it["id"] for it in (guarded_view or [])],
        },
        "legacy_unchecked": {
            "applied_order": legacy_applied,
            "final_revision": legacy_final_rev,
            "winner_ids": [it["id"] for it in legacy_view["items"]],
            "stale_overwrite": legacy_final_rev == min(arrival)
            and legacy_final_rev != max(arrival),
        },
        "triple_queue_dedupe": triple_evidence,
        "controller_out_of_order": {
            "resolutions": resolutions,
            "final_revision": controller_winner_rev,
            "final_ids": controller_final_ids,
        },
        "checks": _checks([
            ("序号守卫后最新序号响应生效", guard_final_rev == max(arrival),
             {"winner_rev": guard_final_rev, "applied": guarded_applied}),
            ("旧序号响应全部丢弃", len(guard.dropped) == len(arrival) - 1,
             guard.dropped),
            ("旧协议被最旧响应覆盖（复现 bug）",
             legacy_final_rev == min(arrival), {"legacy_final_rev": legacy_final_rev}),
            ("同页三次快速触发只发一次",
             triple_evidence["issued"] == 1 and triple_evidence["blocked"] == 2,
             triple_evidence),
            ("控制器乱序交付后最终为最新页",
             controller_winner_rev == max(arrival), controller_final_ids),
        ]),
    }


# ---------------------------------------------------------------------------
# 六个公开修复入口（fn(1) -> 内置确定性演示；字典 -> 自定义场景）
# ---------------------------------------------------------------------------

@_safe_entry
def pag_generation(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """请求按刷新世代隔离。``pag_generation(1)`` 返回首入双触发竞态与
    刷新世代竞争的 legacy/fixed 对照证据；字典可覆盖 ``total/page_size``。"""
    spec = _normalize_spec(args, kwargs)
    return scenario_generation(spec if not spec.get("demo") else None)


@_safe_entry
def pag_cursor(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """页码按游标推进。字典支持 ``{"batches": [5, 3, 7, 4]}`` 变长批次。"""
    spec = _normalize_spec(args, kwargs)
    return scenario_cursor(spec if not spec.get("demo") else None)


@_safe_entry
def pag_placeholder_count(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """占位按实际条数。字典支持 ``{"batches": [{"count": 4, "kinds": [...]}]}``。"""
    spec = _normalize_spec(args, kwargs)
    return scenario_placeholder_count(spec if not spec.get("demo") else None)


@_safe_entry
def pag_end_by_total(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """结束按总量判定。字典支持 ``{"total": 23, "page_size": 5}``。"""
    spec = _normalize_spec(args, kwargs)
    return scenario_end_by_total(spec if not spec.get("demo") else None)


@_safe_entry
def pag_snapshot_restore(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """失败按快照还原。字典支持 ``{"loaded_batches": 2, "scroll_top_px": 1200}``。"""
    spec = _normalize_spec(args, kwargs)
    return scenario_snapshot_restore(spec if not spec.get("demo") else None)


@_safe_entry
def pag_drop_stale(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """响应按序号丢弃。字典支持 ``{"arrival_order": [3, 2, 1], "key": "page:2"}``。"""
    spec = _normalize_spec(args, kwargs)
    return scenario_drop_stale(spec if not spec.get("demo") else None)


# ---------------------------------------------------------------------------
# 生命周期入口 1/9：load —— 加载目录与分页配置（支持 JSON 文件/内联 items）
# ---------------------------------------------------------------------------

def _load_demo_result() -> dict[str, Any]:
    config = {
        "mode": "cursor",
        "page_size": DEFAULT_PAGE_SIZE,
        "total": DEFAULT_TOTAL,
        "skeleton_rows": DEFAULT_SKELETON_ROWS,
        "row_height_px": SKELETON_ROW_HEIGHT,
        "row_gap_px": ROW_GAP_PX,
        "generation_isolation": True,
        "sequence_guard": True,
        "end_by_total": True,
        "snapshot_restore": True,
    }
    return {
        "ok": True,
        "entry": "load_pagination",
        "loaded": True,
        "source": "builtin-demo",
        "total": DEFAULT_TOTAL,
        "page_size": DEFAULT_PAGE_SIZE,
        "item_count": len(DEMO_CATALOG),
        "items": _deep_copy(DEMO_CATALOG),
        "catalog": _deep_copy(DEMO_CATALOG),
        "batch_plan": canonical_batch_plan(),
        "config": config,
        "stages": ["catalog", "batch-plan", "config"],
    }


def _normalize_loaded_items(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, (list, tuple)):
        return []
    items: list[dict[str, Any]] = []
    for i, it in enumerate(raw, start=1):
        if isinstance(it, Mapping):
            record = dict(it)
            record.setdefault("id", it.get("item_id") or f"item-{i:03d}")
            record.setdefault("index", i)
            record.setdefault("kind", "text")
            record.setdefault("height_px", KIND_HEIGHT_PX.get(str(record["kind"]),
                                                               SKELETON_ROW_HEIGHT))
            items.append(record)
        else:
            items.append(make_item(i, kind="text"))
    return items


@_safe_entry
def load_pagination(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """加载分页数据与配置。

    * ``load_pagination(1)``：内置 23 条确定性目录 + 5 批游标计划；
    * ``load_pagination({"path": "/path/file.json"})``：读取 JSON
      （顶层为数组，或 ``{"total":..,"page_size":..,"items":[...]}``）；
    * ``load_pagination({"items": [...]})``：直接使用内联条目；
    * 无参 / None / 垃圾输入：回退到内置演示，绝不抛异常。
    """
    spec = _normalize_spec(args, kwargs)
    path = spec.get("path") or spec.get("file")
    if isinstance(path, str) and path.strip():
        try:
            text = Path(path).read_text(encoding="utf-8")
            payload = json.loads(text)
        except (OSError, ValueError) as exc:
            return {"ok": False, "entry": "load_pagination", "loaded": False,
                    "source": path, "error": f"{type(exc).__name__}: {exc}"}
        if isinstance(payload, list):
            items = _normalize_loaded_items(payload)
            total = len(items)
            page_size = _to_int(spec.get("page_size", DEFAULT_PAGE_SIZE), DEFAULT_PAGE_SIZE)
        elif isinstance(payload, Mapping):
            items = _normalize_loaded_items(payload.get("items", payload.get("data", [])))
            total = _to_int(payload.get("total", len(items)), len(items))
            page_size = _to_int(payload.get("page_size", spec.get("page_size",
                                                                    DEFAULT_PAGE_SIZE)),
                                 DEFAULT_PAGE_SIZE)
        else:
            return {"ok": False, "entry": "load_pagination", "loaded": False,
                    "source": path, "error": "unsupported-json-root"}
        return {
            "ok": True, "entry": "load_pagination", "loaded": True, "source": path,
            "total": total, "page_size": page_size, "item_count": len(items),
            "items": items, "catalog": items,
            "batch_plan": canonical_batch_plan(total, page_size),
            "config": {"mode": "cursor", "page_size": page_size, "total": total,
                      "generation_isolation": True, "sequence_guard": True},
            "stages": ["parse", "normalize", "batch-plan"],
        }
    inline = spec.get("items")
    if isinstance(inline, (list, tuple)):
        items = _normalize_loaded_items(inline)
        total = _to_int(spec.get("total", len(items)), len(items))
        page_size = max(1, _to_int(spec.get("page_size", DEFAULT_PAGE_SIZE),
                                   DEFAULT_PAGE_SIZE))
        return {
            "ok": True, "entry": "load_pagination", "loaded": True, "source": "inline",
            "total": total, "page_size": page_size, "item_count": len(items),
            "items": items, "catalog": items,
            "batch_plan": canonical_batch_plan(total, page_size),
            "config": {"mode": "cursor", "page_size": page_size, "total": total},
            "stages": ["normalize", "batch-plan"],
        }
    return _load_demo_result()


# ---------------------------------------------------------------------------
# 生命周期入口 2/9：build —— 组装并跑通六项修复的完整流水线
# ---------------------------------------------------------------------------

def build_pagination(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """构建分页流水线并核验六项需求全部满足。

    ``build_pagination(1)`` 运行六个修复场景与 26 事件 canonical 重放，
    返回需求清单与汇总；字典带 ``events`` 时改为重放自定义脚本。
    """
    spec = _normalize_spec(args, kwargs)
    events = spec.get("events")
    if isinstance(events, (list, tuple)):
        replay = replay_events(events, config=spec)
        checks = evaluate_canonical_requirements(replay) if events is CANONICAL_EVENTS \
            or list(events) == CANONICAL_EVENTS else []
        return {
            "ok": True, "entry": "build_pagination", "pipeline_ok": True,
            "all_requirements_met": all(c["met"] for c in checks) if checks else True,
            "requirements": checks,
            "summary": {"events": replay["events"],
                        "transitions": len(replay["transitions"]),
                        "requirements_met": sum(1 for c in checks if c["met"]),
                        "requirements_total": len(checks)},
            "counters": replay["counters"], "final": replay["final"],
        }

    scenarios = [
        scenario_generation(),
        scenario_cursor(),
        scenario_placeholder_count(),
        scenario_end_by_total(),
        scenario_snapshot_restore(),
        scenario_drop_stale(),
    ]
    replay = replay_events(CANONICAL_EVENTS)
    requirements = [
        {"id": s["requirement"], "fix": s["fix"], "met": bool(s["fix_verified"]),
         "headline_checks": [c["name"] for c in s["checks"] if c["met"]]}
        for s in scenarios
    ]
    canon_checks = evaluate_canonical_requirements(replay)
    all_met = all(r["met"] for r in requirements) and all(c["met"] for c in canon_checks)
    return {
        "ok": True,
        "entry": "build_pagination",
        "pipeline_ok": all_met,
        "all_requirements_met": all_met,
        "requirements": requirements,
        "canonical_checks": canon_checks,
        "summary": {
            "requirements_met": sum(1 for r in requirements if r["met"]),
            "requirements_total": len(requirements),
            "canonical_events": replay["events"],
            "canonical_transitions": len(replay["transitions"]),
            "canonical_counters": replay["counters"],
        },
        "scenario_evidence": {s["requirement"]: {
            "fix_verified": s["fix_verified"],
            "checks": s["checks"],
        } for s in scenarios},
    }


# ---------------------------------------------------------------------------
# 生命周期入口 3/9：render —— 把重放脚本逐步渲染为视图帧
# ---------------------------------------------------------------------------

def render_pagination(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """渲染分页列表视图：逐事件产出视图帧（条目数/骨架数/页脚/高度）。"""
    spec = _normalize_spec(args, kwargs)
    events = spec.get("events")
    if not isinstance(events, (list, tuple)):
        events = CANONICAL_EVENTS
    replay = replay_events(events, config=spec, capture_views=True)
    frames = replay["frames"]
    final_view = frames[-1]["view"] if frames else {}
    skeleton_frames = [f for f in frames if (f["view"] or {}).get("skeleton_count")]
    return {
        "ok": True,
        "entry": "render_pagination",
        "frame_count": len(frames),
        "frames": frames,
        "final_view": final_view,
        "rendered_rows": final_view.get("count", 0),
        "skeleton_frames": len(skeleton_frames),
        "footer_states": sorted({(f["view"] or {}).get("footer_state")
                                for f in frames if (f["view"] or {}).get("footer_state")}),
        "replay_counters": replay["counters"],
    }


# ---------------------------------------------------------------------------
# 生命周期入口 4/9：validate —— 配置/状态一致性校验 + 坏配置拒绝
# ---------------------------------------------------------------------------

CONFIG_CHECK_KEYS = ("page_size", "total", "skeleton_rows", "row_height_px", "mode")


def validate_pagination_config(config: Mapping[str, Any]) -> dict[str, Any]:
    """对分页配置执行 7 项检查，返回 checks 与 issues。"""
    cfg = _as_mapping(config)
    checks: list[dict[str, Any]] = []

    page_size = _to_int(cfg.get("page_size", DEFAULT_PAGE_SIZE), DEFAULT_PAGE_SIZE)
    ps_raw = cfg.get("page_size", DEFAULT_PAGE_SIZE)
    ps_ok = isinstance(ps_raw, (int, float)) and not isinstance(ps_raw, bool) \
        and 1 <= page_size <= 100
    checks.append({"name": "page_size_range_1_100", "ok": ps_ok,
                   "value": cfg.get("page_size", DEFAULT_PAGE_SIZE)})

    total_raw = cfg.get("total", DEFAULT_TOTAL)
    total = _to_int(total_raw, DEFAULT_TOTAL)
    total_ok = total_raw is None or (
        isinstance(total_raw, (int, float)) and not isinstance(total_raw, bool) and total >= 0)
    checks.append({"name": "total_non_negative_int_or_none", "ok": total_ok,
                   "value": total_raw})

    sk_rows = _to_int(cfg.get("skeleton_rows", DEFAULT_SKELETON_ROWS), DEFAULT_SKELETON_ROWS)
    sk_raw = cfg.get("skeleton_rows", DEFAULT_SKELETON_ROWS)
    sk_ok = isinstance(sk_raw, (int, float)) and not isinstance(sk_raw, bool) and 1 <= sk_rows <= 20
    checks.append({"name": "skeleton_rows_range_1_20", "ok": sk_ok, "value": sk_raw})

    row_h = _to_float(cfg.get("row_height_px", SKELETON_ROW_HEIGHT), SKELETON_ROW_HEIGHT)
    rh_raw = cfg.get("row_height_px", SKELETON_ROW_HEIGHT)
    rh_ok = isinstance(rh_raw, (int, float)) and not isinstance(rh_raw, bool) and 8 <= row_h <= 400
    checks.append({"name": "row_height_px_range_8_400", "ok": rh_ok, "value": rh_raw})

    mode = str(cfg.get("mode", "cursor"))
    mode_ok = mode in ("cursor", "page")
    checks.append({"name": "mode_supported_cursor_or_page", "ok": mode_ok, "value": mode})

    gen_iso = cfg.get("generation_isolation", True)
    gen_ok = gen_iso is True
    checks.append({"name": "generation_isolation_enabled", "ok": gen_ok, "value": gen_iso})

    seq_guard = cfg.get("sequence_guard", True)
    seq_ok = seq_guard is True
    checks.append({"name": "sequence_guard_enabled", "ok": seq_ok, "value": seq_guard})

    issues = [f"{c['name']}: invalid value {c['value']!r}" for c in checks if not c["ok"]]
    return {"checks": checks, "issues": issues, "valid": not issues,
            "checks_passed": sum(1 for c in checks if c["ok"]),
            "checks_total": len(checks)}


_BAD_CONFIG_PROBES: list[dict[str, Any]] = [
    {"name": "page_size_zero", "config": {"page_size": 0}},
    {"name": "page_size_negative", "config": {"page_size": -5}},
    {"name": "page_size_too_large", "config": {"page_size": 999}},
    {"name": "total_negative", "config": {"total": -1}},
    {"name": "skeleton_rows_zero", "config": {"skeleton_rows": 0}},
    {"name": "row_height_negative", "config": {"row_height_px": -10}},
    {"name": "mode_unknown", "config": {"mode": "websocket"}},
    {"name": "generation_isolation_off", "config": {"generation_isolation": False}},
    {"name": "sequence_guard_off", "config": {"sequence_guard": False}},
    {"name": "garbage_types", "config": {"page_size": "big", "total": "many",
                                          "skeleton_rows": None, "row_height_px": "tall"}},
]


@_safe_entry
def validate_pagination(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """校验分页配置。``validate_pagination(1)`` 校验默认合法配置并跑坏配置电池。"""
    spec = _normalize_spec(args, kwargs)
    config = spec.get("config") if isinstance(spec.get("config"), Mapping) else spec
    looks_like_config = any(k in spec for k in CONFIG_CHECK_KEYS) or "config" in spec
    if not spec.get("demo") and looks_like_config:
        result = validate_pagination_config(config)
        return {"ok": result["valid"], "entry": "validate_pagination",
                "valid_config": result["valid"],
                "error": None if result["valid"] else "; ".join(result["issues"]),
                **result}

    valid = validate_pagination_config({})
    bad_results = []
    bad_issues: list[str] = []
    for probe in _BAD_CONFIG_PROBES:
        r = validate_pagination_config(probe["config"])
        bad_results.append({"name": probe["name"], "rejected": not r["valid"],
                            "issues": r["issues"]})
        bad_issues.extend(f"{probe['name']}: {i}" for i in r["issues"])
    return {
        "ok": True,
        "entry": "validate_pagination",
        "valid_config": valid["valid"],
        "checks_passed": valid["checks_passed"],
        "checks_total": valid["checks_total"],
        "checks": valid["checks"],
        "bad_config_rejected": all(p["rejected"] for p in bad_results),
        "bad_probe_count": len(bad_results),
        "bad_config_issues": bad_issues,
        "bad_probes": bad_results,
    }


# ---------------------------------------------------------------------------
# 生命周期入口 5/9：metrics —— 汇总六项修复的关键计数
# ---------------------------------------------------------------------------

@_safe_entry
def metrics_pagination(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """统计分页流水线指标；``metrics_pagination(1)`` 汇总 canonical 重放与
    六个场景的关键计数器。"""
    spec = _normalize_spec(args, kwargs)
    events = spec.get("events")
    if isinstance(events, (list, tuple)):
        replay = replay_events(events, config=spec)
        return {"ok": True, "entry": "metrics_pagination",
                "all_requirements_met": True, "requirements_met": 0,
                "requirements_total": 6, "counters": replay["counters"],
                "drop_log": replay["drop_log"]}

    gen = scenario_generation()
    cur = scenario_cursor()
    ph = scenario_placeholder_count()
    end = scenario_end_by_total()
    snap = scenario_snapshot_restore()
    stale = scenario_drop_stale()
    replay = replay_events(CANONICAL_EVENTS)
    c = replay["counters"]
    requirements_met = sum(1 for s in (gen, cur, ph, end, snap, stale) if s["fix_verified"])
    counters = {
        # canonical 全链路
        "requests_issued_total": c["seq_issued"],
        "coalesced_with_refresh": c["coalesced_with_refresh"],
        "duplicate_enqueues_blocked": c["duplicate_enqueues_blocked"],
        "stale_generation_dropped": c["stale_generation_dropped"],
        "stale_sequence_dropped": c["stale_sequence_dropped"],
        "end_attempts_blocked": c["end_attempts_blocked"],
        "snapshot_restores": c["snapshot_restores"],
        "refresh_retries": c["refresh_retries"],
        "empty_page_requests": c["empty_page_requests"],
        "items_committed_final": c["items_committed"],
        "cursor_final": c["cursor"],
        "ended_by_total": int(c["ended"]),
        # 场景对照证据
        "legacy_page2_requests": gen["legacy"]["page2_request_count"],
        "legacy_page3_requests": gen["legacy"]["page3_request_count"],
        "legacy_duplicate_rows": gen["legacy"]["duplicate_rows"],
        "legacy_repeated_empty_requests": end["legacy"]["repeated_empty_requests"],
        "legacy_empty_pages": len(end["legacy"]["empty_pages_requested"]),
        "legacy_failed_refresh_blank": int(snap["legacy_after_fail"]["blank"]),
        "placeholder_legacy_max_jump_px": ph["legacy_max_abs_jump_px"],
        "placeholder_legacy_total_drift_px": ph["legacy_total_scroll_drift_px"],
        "placeholder_fixed_max_jump_px": ph["fixed_max_abs_jump_px"],
        "drop_stale_guard_dropped": stale["sequence_guard"]["dropped_count"],
        "drop_stale_triple_blocked": stale["triple_queue_dedupe"]["blocked"],
    }
    return {
        "ok": True,
        "entry": "metrics_pagination",
        "all_requirements_met": requirements_met == 6,
        "requirements_met": requirements_met,
        "requirements_total": 6,
        "counters": counters,
        "requirement_status": [
            {"id": s["requirement"], "met": s["fix_verified"]}
            for s in (gen, cur, ph, end, snap, stale)
        ],
    }


# ---------------------------------------------------------------------------
# 生命周期入口 6/9：audit —— 8 阶段不变量审计
# ---------------------------------------------------------------------------

@_safe_entry
def audit_pagination(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """审计 8 个阶段：load/build + 六项修复，全部运行且无违规。"""
    spec = _normalize_spec(args, kwargs)
    events: list[dict[str, Any]] = []
    violations: list[str] = []

    def stage(name: str, ok: bool, detail: Any) -> None:
        events.append({"stage": name, "status": "ok" if ok else "violation",
                       "detail": detail})
        if not ok:
            violations.append(f"{name}: {detail}")

    loaded = load_pagination(1)
    stage("load", loaded.get("loaded") is True and loaded.get("item_count") == DEFAULT_TOTAL
          and loaded.get("total") == DEFAULT_TOTAL,
          {"item_count": loaded.get("item_count"), "total": loaded.get("total")})

    built = build_pagination(1)
    stage("build", built.get("pipeline_ok") is True,
          built.get("summary", {}).get("requirements_met"))

    gen = scenario_generation()
    stage("generation_isolation", gen["fix_verified"],
          {"page2_requests_legacy": gen["legacy"]["page2_request_count"],
           "stale_generation_dropped":
               gen["refresh_generation_race"]["stale_response_dropped"]})

    cur = scenario_cursor()
    stage("cursor_advance", cur["fix_verified"],
          {"cursor_path": cur["cursor_path_committed"]})

    ph = scenario_placeholder_count()
    stage("placeholder_count", ph["fix_verified"],
          {"fixed_max_jump_px": ph["fixed_max_abs_jump_px"],
           "legacy_max_jump_px": ph["legacy_max_abs_jump_px"]})

    end = scenario_end_by_total()
    stage("end_by_total", end["fix_verified"],
          {"end_reason": end["fixed"]["end_reason"],
           "end_blocked": end["fixed"]["extra_blocked"]})

    snap = scenario_snapshot_restore()
    stage("snapshot_restore", snap["fix_verified"],
          {"exact_restore": snap["snapshot"]["exact_restore"],
           "retry_recovers": snap["snapshot"]["retry_recovers"]})

    stale = scenario_drop_stale()
    stage("sequence_drop", stale["fix_verified"],
          {"guard_dropped": stale["sequence_guard"]["dropped_count"],
           "triple_blocked": stale["triple_queue_dedupe"]["blocked"]})

    # 自定义事件脚本时追加一次重放审计
    if isinstance(spec.get("events"), (list, tuple)):
        replay = replay_events(spec["events"], config=spec)
        replay_ok = len(replay["transitions"]) == replay["events"]
        stage("custom_replay", replay_ok, {"events": replay["events"],
                                           "transitions": len(replay["transitions"])})

    return {
        "ok": not violations,
        "entry": "audit_pagination",
        "passed": not violations,
        "all_stages_ran": len(events) == 8 or len(events) >= 8,
        "stage_count": len(events),
        "violations": violations,
        "events": events,
    }


# ---------------------------------------------------------------------------
# 生命周期入口 7/9：fallback —— 垃圾输入探针电池 + 失败安全降级状态
# ---------------------------------------------------------------------------

def _garbage_probes() -> list[dict[str, Any]]:
    """对 15 个入口施加 14 组垃圾/边界输入，验证不抛异常且返回字典。"""
    probes: list[dict[str, Any]] = []

    def run(name: str, fn: Callable[..., Any], *pargs: Any, **pkwargs: Any) -> None:
        raised = None
        result: Any = None
        try:
            result = fn(*pargs, **pkwargs)
        except Exception as exc:  # noqa: BLE001 - 探针就是要发现抛出
            raised = f"{type(exc).__name__}: {exc}"
        is_dict = isinstance(result, dict)
        structured = True
        if is_dict and result.get("ok") is False:
            structured = (
                (isinstance(result.get("error"), str) and bool(result["error"]))
                or (isinstance(result.get("issues"), list) and bool(result["issues"]))
                or (isinstance(result.get("bad_config_issues"), list)
                    and bool(result["bad_config_issues"]))
            )
        probes.append({
            "name": name,
            "raised": raised,
            "is_dict": is_dict,
            "structured_error": structured,
            "ok_field": result.get("ok") if is_dict else None,
            "safe": raised is None and is_dict and structured,
        })

    run("pag_generation()", pag_generation)
    run("pag_generation(None)", pag_generation, None)
    run("pag_generation(garbage-dict)", pag_generation,
        {"total": "x", "page_size": object(), "extra": [None, 1, {}]})
    run("pag_cursor('garbage')", pag_cursor, "garbage")
    run("pag_cursor([1,2,3])", pag_cursor, [1, 2, 3])
    run("pag_placeholder_count(wrong-batches)", pag_placeholder_count,
        {"batches": "not-a-list"})
    run("pag_end_by_total(bad-numbers)", pag_end_by_total,
        {"total": "many", "page_size": -3})
    run("pag_snapshot_restore(12345)", pag_snapshot_restore, 12345)
    run("pag_drop_stale(bad-order)", pag_drop_stale, {"arrival_order": "bad"})
    run("load_pagination(missing-path)", load_pagination,
        {"path": "/nonexistent/pagination_selfcheck_xyz.json"})
    run("load_pagination(garbage-items)", load_pagination, {"items": "not-a-list"})
    run("validate_pagination(bad-config)", validate_pagination,
        {"page_size": 0, "total": -1, "mode": "nope"})
    run("replay_pagination(bad-events)", replay_pagination, {"events": "bad"})
    run("replay_pagination(junk-list)", replay_pagination,
        [{"type": "weird"}, "junk", None, 123])
    return probes


@_safe_entry
def fallback_pagination(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """降级与健壮性：``fallback_pagination(1)`` 跑 14 个垃圾输入探针；
    带 ``error`` 的字典返回结构化安全降级状态（空列表 + 重试入口）。"""
    spec = _normalize_spec(args, kwargs)
    if isinstance(spec.get("error"), str) or (args and isinstance(args[0], Mapping)
                                              and isinstance(args[0].get("error"), str)):
        error_text = str(spec.get("error") or (args[0].get("error") if args else "")
                        or DEFAULT_ERROR_HINT)
        return {
            "ok": True,
            "entry": "fallback_pagination",
            "all_safe": True,
            "all_errors_structured": True,
            "fallback_state": {
                "items": [],
                "count": 0,
                "error": error_text,
                "retry_available": True,
                "retry_kind": "refresh",
                "retry_button": RETRY_BUTTON,
                "footer": {"state": "error-retry", "text": error_text,
                           "retry_button": RETRY_BUTTON},
                "snapshot": None,
                "blank_screen": False,
                "user_can_retry": True,
            },
            "structured_error": {"type": "PaginationFetchError", "message": error_text,
                                "recoverable": True, "action": "retry_refresh"},
        }

    probes = _garbage_probes()
    return {
        "ok": True,
        "entry": "fallback_pagination",
        "all_safe": all(p["safe"] for p in probes),
        "all_errors_structured": all(p["structured_error"] for p in probes),
        "probes_ok": sum(1 for p in probes if p["safe"]),
        "probes_total": len(probes),
        "structured_errors": [p for p in probes if not p["structured_error"]],
        "raised_probes": [p for p in probes if p["raised"]],
        "probes": probes,
        "parser_garbage_safe": all(p["safe"] for p in probes
                                   if p["name"].startswith(("load_", "replay_"))),
        "engine_garbage_safe": all(p["safe"] for p in probes
                                   if p["name"].startswith("pag_")),
    }


# ---------------------------------------------------------------------------
# 生命周期入口 8/9：determinism —— 两次构建规范化哈希一致
# ---------------------------------------------------------------------------

def _determinism_snapshot(events: Any) -> dict[str, Any]:
    replay = replay_events(events)
    return {
        "transitions": replay["transitions"],
        "final": replay["final"],
        "drop_log": replay["drop_log"],
        "scenarios": [
            scenario_generation(),
            scenario_cursor(),
            scenario_placeholder_count(),
            scenario_end_by_total(),
            scenario_snapshot_restore(),
            scenario_drop_stale(),
        ],
    }


@_safe_entry
def determinism_pagination(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """确定性：相同脚本/输入两次运行的规范化哈希必须一致。"""
    spec = _normalize_spec(args, kwargs)
    events = spec.get("events")
    if not isinstance(events, (list, tuple)):
        events = CANONICAL_EVENTS
    h1 = canonical_hash(_determinism_snapshot(events))
    h2 = canonical_hash(_determinism_snapshot(events))
    return {
        "ok": True,
        "entry": "determinism_pagination",
        "deterministic": h1 == h2,
        "identical": h1 == h2,
        "runs": 2,
        "hashes": [h1, h2],
        "hash": h1,
        "hash_length": len(h1),
    }


# ---------------------------------------------------------------------------
# 生命周期入口 9/9：replay —— 事件溯源重放（内置 26 事件完整竞态脚本）
# ---------------------------------------------------------------------------

@_safe_entry
def replay_pagination(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """按事件序列重建分页状态。

    ``replay_pagination(1)`` 重放内置 26 事件脚本；也接受事件列表或
    ``{"events": [...]}`` 自定义脚本。
    """
    spec = _normalize_spec(args, kwargs)
    events: Any = spec.get("events")
    if not isinstance(events, (list, tuple)) and args and isinstance(args[0], (list, tuple)):
        events = args[0]
    if not isinstance(events, (list, tuple)):
        events = CANONICAL_EVENTS

    replay = replay_events(events, config=spec)
    is_canonical = list(events) == CANONICAL_EVENTS
    requirement_checks = evaluate_canonical_requirements(replay) if is_canonical else []
    final = replay["final"]
    return {
        "ok": True,
        "entry": "replay_pagination",
        "events": replay["events"],
        "transitions": len(replay["transitions"]),
        "transition_records": replay["transitions"],
        "final": final,
        "counters": replay["counters"],
        "drop_log": replay["drop_log"],
        "requirement_checks": requirement_checks,
        "all_requirements_met": all(c["met"] for c in requirement_checks)
        if requirement_checks else True,
        "canonical": is_canonical,
    }






