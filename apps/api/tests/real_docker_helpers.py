"""Helpers for tests that drive a REAL Docker daemon."""

class _OnlyPrefixed:
    """Collection view that lists only this test's objects: the shifted clock makes EVERY managed
    object look 30 minutes old, so a real scan running on the dev machine must stay invisible."""

    def __init__(self, collection, prefixes):
        self._c, self._prefixes = collection, tuple(prefixes)

    def list(self, **kw):
        return [o for o in self._c.list(**kw) if o.name.startswith(self._prefixes)]


class ClockShiftedClient:
    """The real client, except that the daemon claims it is `now` and only objects whose name starts with a prefix are visible."""

    def __init__(self, real, now, *prefixes):
        self._real, self._now = real, now
        self.containers = _OnlyPrefixed(real.containers, prefixes)
        self.volumes = _OnlyPrefixed(real.volumes, prefixes)

    def info(self):
        info = dict(self._real.info())
        info["SystemTime"] = self._now.isoformat().replace("+00:00", "Z")
        return info

    def ping(self):
        return self._real.ping()
