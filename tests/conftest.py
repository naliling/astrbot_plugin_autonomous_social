"""全局测试夹具。

v4.3.6 的生活线（social/life.py）会给任何「Core 没给数据」的空 body 补一句她自己
生活里的小事。大量既有用例在断言「Core 派生链到底产出了什么」，生活线一插进来，
精确断言就会被多出来的那一句打乱——那些用例测的不是生活线。

所以默认关掉；要测生活线本身的文件（tests/test_life.py）在自己的 autouse fixture
里再打开。
"""
import pytest


@pytest.fixture(autouse=True)
def _disable_life_line(monkeypatch):
    from social import life

    monkeypatch.setattr(life, "LIFE_ENABLED", False)
