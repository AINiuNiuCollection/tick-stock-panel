"""扶摇出网代理配置单测 (2026-12-07 修复: NO_PROXY='*' → MWG 302 拦截)。

覆盖: resolve_proxy 三级优先 (显式 / off 禁用 / 系统探测 / 归一化 / 坏值),
FuyaoClient 将 proxy/verify 注入 httpx.Client, download_dump 流式下载同参数。
"""

from __future__ import annotations

import pytest

from app.plugins.fuyao import provider
from app.plugins.fuyao.client import FuyaoClient


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(provider.PROXY_ENV, raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("http_proxy", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)


class TestResolveProxy:
    def test_explicit_host_port_normalized(self, monkeypatch):
        monkeypatch.setenv(provider.PROXY_ENV, "proxyhk.huawei.com:8080")
        assert provider.resolve_proxy() == "http://proxyhk.huawei.com:8080"

    def test_explicit_url_kept(self, monkeypatch):
        monkeypatch.setenv(provider.PROXY_ENV, "http://proxyhk.huawei.com:8080")
        assert provider.resolve_proxy() == "http://proxyhk.huawei.com:8080"

    @pytest.mark.parametrize("off", ["off", "0", "false", "none", "OFF", " False "])
    def test_off_values_disable(self, monkeypatch, off):
        monkeypatch.setenv(provider.PROXY_ENV, off)
        assert provider.resolve_proxy() is None

    def test_unset_no_system_proxy_returns_none(self, monkeypatch):
        import urllib.request

        monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
        assert provider.resolve_proxy() is None

    def test_unset_falls_back_to_system_proxy(self, monkeypatch):
        import urllib.request

        monkeypatch.setattr(
            urllib.request, "getproxies",
            lambda: {"https": "http://sys-proxy:3128"},
        )
        assert provider.resolve_proxy() == "http://sys-proxy:3128"


class TestClientWiring:
    def test_client_passes_proxy_and_verify_to_httpx(self, monkeypatch):
        captured: dict = {}

        class _FakeHTTP:
            def close(self):
                pass

        def _fake_client(**kwargs):
            captured.update(kwargs)
            return _FakeHTTP()

        monkeypatch.setattr("app.plugins.fuyao.client.httpx.Client", _fake_client)
        FuyaoClient(api_key="k", proxy="http://p:8080", verify=False)
        assert captured["proxy"] == "http://p:8080"
        assert captured["verify"] is False

    def test_client_default_verify_false(self, monkeypatch):
        captured: dict = {}

        class _FakeHTTP:
            def close(self):
                pass

        def _fake_client(**kwargs):
            captured.update(kwargs)
            return _FakeHTTP()

        monkeypatch.setattr("app.plugins.fuyao.client.httpx.Client", _fake_client)
        FuyaoClient(api_key="k")
        assert captured["proxy"] is None
        assert captured["verify"] is False  # 企业代理 MITM 证书兼容, 对齐 eastmoney 先例

    def test_download_dump_uses_same_proxy(self, monkeypatch, tmp_path):
        """预签名 URL 流式下载也须走同一代理(对象存储出网同样被拦截)。"""
        import app.plugins.fuyao.client as fuyao_client_mod

        client = FuyaoClient(api_key="k", proxy="http://p:8080", verify=False)

        captured: dict = {}

        class _FakeResp:
            status_code = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_bytes(self, _n):
                yield b"x"

        def _fake_stream(method, url, **kwargs):
            captured.update(kwargs)
            return _FakeResp()

        monkeypatch.setattr(fuyao_client_mod.httpx, "stream", _fake_stream)
        monkeypatch.setattr(
            client, "dump_download_url",
            lambda kind: {"presigned_url": "https://objstore/releases/20261207/dump.parquet"},
        )
        dest = client.download_dump("daily-k", tmp_path / "d.parquet")
        assert dest.exists()
        assert captured["proxy"] == "http://p:8080"
        assert captured["verify"] is False
