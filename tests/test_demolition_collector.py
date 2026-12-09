"""Demolition collector gates — unconfigured means off, not an error per cycle."""


class TestDemolitionOffGate:
    def test_unconfigured_returns_empty_without_fetching(self, monkeypatch):
        import collectors.demolition.collect_demolition as mod

        def _must_not_fetch(*a, **kw):
            raise AssertionError("unconfigured collector must not fetch")

        monkeypatch.setattr(mod.urllib.request, "urlopen", _must_not_fetch)
        assert mod.collect_sessions(base_url="") == []
        assert mod.collect_session_status(base_url="") is None
        assert mod.find_tracked_sessions(base_url="") == []

    def test_configured_still_fetches(self, monkeypatch):
        import collectors.demolition.collect_demolition as mod

        class Resp:
            def read(self):
                return b'[]'

        monkeypatch.setattr(mod.urllib.request, "urlopen", lambda *a, **kw: Resp())
        assert mod.collect_sessions(base_url="https://demolition.example") == []
