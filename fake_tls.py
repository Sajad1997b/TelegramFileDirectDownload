"""MTProxy Fake TLS (ee secrets), using the TelethonFakeTLS package."""
from TelethonFakeTLS import ConnectionTcpMTProxyFakeTLS


class FakeTLS(ConnectionTcpMTProxyFakeTLS):
    async def _init_fake_tls_conn(self):
        await super()._init_fake_tls_conn()
        # Telethon awaits wait_closed() on disconnect; the wrapper lacks it
        raw = self._writer.upstream

        class Writer(type(self._writer)):
            __slots__ = ()

            async def wait_closed(self):
                await raw.wait_closed()

        self._writer = Writer(raw)
