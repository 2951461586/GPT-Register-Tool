"""heavy lane 容量不变量（round3 P2-15）。

``recovery_batch._heavy_lane_slots`` 必须保证：**只要 worker 池 >= 2，
heavy lane 就严格小于池大小**。

heavy lane（browser fallback）存在的意义是给便宜的 HTTP probe 留余量。一旦它的
容量等于池大小，慢恢复就能占满所有 worker，``browser_slots`` semaphore 形同虚设
—— 而 acquire 是阻塞式的（``recovery_batch.py:270/320``），所以表现不是"丢账号"，
而是**轻 probe 排队等重活**。

2026-12-30: 这条不变量现在只约束 browser lane。relogin lane 在
``_liveness_slots`` 里用满整个池 —— 100 个全 401 账号的批次里，6 个 relogin 槽
把 8 个 worker 中的 2 个整批阻塞在信号量上，73/100 完成后 27 个 ``batch_timeout``
（每个 relogin 均值 138 s）。全是 relogin 的批次里没有轻 probe 需要保护。

旧公式 ``max(1, min(max_workers, max(2, max_workers // 2)))`` 里的 ``max(2, ...)``
下限在小并发下会反向压过 ``max_workers``：``max_workers=2`` 算出来是 2。
而 **2 正是配置默认值**（``account_health_queue.py:121`` 的
``int(health.get("workers") or 2)``）—— 默认配置下这个隔离从来没生效过。
"""

import pytest

from sms_tool.accounts.recovery_batch import _heavy_lane_slots, _liveness_slots


# (max_workers, expected) —— 覆盖边界（1/2/3）与大池等比放大
# 2026-12-16: ratio 1/2 -> 3/4. A 25-account all-401 liveness batch spent 386s
# bounded by 4 relogin slots while cheap probes (~1s) waited behind them; 8
# workers now get 6 heavy slots (still strictly narrower than the pool).
_EXPECTED = {
    1: 1,
    2: 1,
    3: 2,
    4: 3,
    5: 3,
    6: 4,
    7: 5,
    8: 6,
    12: 9,
    16: 12,
}


@pytest.mark.parametrize("max_workers, expected", sorted(_EXPECTED.items()))
def test_expected_capacity(max_workers, expected):
    assert _heavy_lane_slots(max_workers) == expected


@pytest.mark.parametrize("max_workers", range(2, 33))
def test_strictly_narrower_than_the_pool(max_workers):
    """核心不变量 —— 池 >= 2 时 heavy lane 必须严格小于池。"""
    slots = _heavy_lane_slots(max_workers)
    assert 1 <= slots < max_workers


def test_single_worker_pool_has_no_room_to_isolate():
    """1 个 worker 时物理上无法隔离，但必须返回 1 —— 返回 0 会让所有重活直接 skip。"""
    assert _heavy_lane_slots(1) == 1


def test_degenerate_pools_never_return_zero():
    """负向测试：0 / 负数池不能算出 0 或负数容量。"""
    for max_workers in (-5, 0, 1):
        assert _heavy_lane_slots(max_workers) >= 1


def test_capacity_scales_with_large_pools():
    """负向测试：不能退化成常量。大池必须等比放大，否则并发上不去。"""
    assert _heavy_lane_slots(32) > _heavy_lane_slots(8)
    assert _heavy_lane_slots(8) > _heavy_lane_slots(2)


@pytest.mark.parametrize("workers, accounts", [(8, 100), (8, 8), (5, 5), (1, 1), (16, 50)])
def test_relogin_lane_uses_the_whole_pool(workers, accounts):
    """relogin 槽必须等于池大小，browser 槽必须严格小于池（池 >= 2 时）。

    2026-12-30 的 100 账号全 401 批次：6 个 relogin 槽 → 73 完成 / 27 超时。
    槽数等于池才能让那 2 个闲置 worker 干活。
    """
    max_workers, browser_slots, relogin_slots = _liveness_slots(workers, accounts)
    assert relogin_slots._value == max_workers
    if max_workers >= 2:
        assert browser_slots._value < max_workers
