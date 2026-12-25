# -*- coding: utf-8 -*-
#
# This file is part of the modbus-proxy project
#
# Copyright (c) 2020-2021 Tiago Coutinho
# Distributed under the GPLv3 license. See LICENSE for more info.


import time
import heapq
import asyncio
import pathlib
import itertools
import collections
import argparse
import warnings
import contextlib
import logging.config
from urllib.parse import urlparse

__version__ = "0.8.0"


DEFAULT_LOG_CONFIG = {
    "version": 1,
    "formatters": {
        "standard": {"format": "%(asctime)s %(levelname)8s %(name)s: %(message)s"}
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "standard"}
    },
    "root": {"handlers": ["console"], "level": "INFO"},
}

log = logging.getLogger("modbus-proxy")

# function codes that only read: the only requests which may be answered
# from the cache
READ_FUNCTIONS = frozenset((1, 2, 3, 4))

PRIORITIES = {"high": 0, "normal": 1, "low": 2}

MAX_CACHE_ENTRIES = 4096

# modbus exception code: gateway target device failed to respond
GATEWAY_TARGET_FAILED = 0x0B


def parse_priority(value):
    """Translate a configured priority (name or number) to a number.

    The lower the number, the earlier the request is served.
    """
    if value is None:
        return PRIORITIES["normal"]
    if isinstance(value, str):
        try:
            return PRIORITIES[value.strip().lower()]
        except KeyError:
            names = ", ".join(PRIORITIES)
            raise ValueError(f"unknown priority {value!r} (expected: {names})")
    return int(value)


class PriorityLock:
    """A lock which is handed to the waiter with the highest priority.

    The lower the priority number, the earlier a waiter is served. Waiters
    with the same priority are served in order of arrival, so with a single
    priority this behaves like asyncio.Lock.
    """

    def __init__(self):
        self._locked = False
        self._waiters = []
        self._counter = itertools.count()

    def locked(self):
        return self._locked

    async def acquire(self, priority=PRIORITIES["normal"]):
        if not self._locked:
            self._locked = True
            return True
        future = asyncio.get_running_loop().create_future()
        heapq.heappush(self._waiters, (priority, next(self._counter), future))
        try:
            await future
        except asyncio.CancelledError:
            if future.done() and not future.cancelled():
                # the lock was handed to us right when we got cancelled
                self.release()
            raise
        return True

    def release(self):
        if not self._locked:
            raise RuntimeError("Lock is not acquired")
        while self._waiters:
            _, _, future = heapq.heappop(self._waiters)
            if not future.done():
                # hand the lock over: it stays locked
                future.set_result(True)
                return
        self._locked = False

    @contextlib.asynccontextmanager
    async def hold(self, priority=PRIORITIES["normal"]):
        await self.acquire(priority)
        try:
            yield self
        finally:
            self.release()


def parse_url(url):
    if "://" not in url:
        url = f"tcp://{url}"
    result = urlparse(url)
    if not result.hostname:
        url = result.geturl().replace("://", "://0")
        result = urlparse(url)
    return result


class Connection:
    def __init__(self, name, reader, writer):
        self.name = name
        self.reader = reader
        self.writer = writer
        self.log = log.getChild(name)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, tb):
        await self.close()

    @property
    def opened(self):
        return (
            self.writer is not None
            and not self.writer.is_closing()
            and not self.reader.at_eof()
        )

    async def close(self):
        if self.writer is not None:
            self.log.info("closing connection...")
            try:
                self.writer.close()
                await self.writer.wait_closed()
            except Exception as error:
                self.log.info("failed to close: %r", error)
            else:
                self.log.info("connection closed")
            finally:
                self.reader = None
                self.writer = None

    async def _write(self, data):
        self.log.debug("sending %r", data)
        self.writer.write(data)
        await self.writer.drain()

    async def write(self, data):
        try:
            await self._write(data)
        except Exception as error:
            self.log.error("writting error: %r", error)
            await self.close()
            return False
        return True

    async def _read(self):
        """Read ModBus TCP message"""
        # TODO: Handle Modbus RTU and ASCII
        header = await self.reader.readexactly(6)
        size = int.from_bytes(header[4:], "big")
        reply = header + await self.reader.readexactly(size)
        self.log.debug("received %r", reply)
        return reply

    async def read(self):
        try:
            return await self._read()
        except asyncio.IncompleteReadError as error:
            if error.partial:
                self.log.error("reading error: %r", error)
            else:
                self.log.info("client closed connection")
            await self.close()
        except Exception as error:
            self.log.error("reading error: %r", error)
            await self.close()


class Client(Connection):
    def __init__(self, reader, writer):
        peer = writer.get_extra_info("peername")
        super().__init__(f"Client({peer[0]}:{peer[1]})", reader, writer)
        host = str(peer[0])
        # IPv4 client on a dual stack socket
        self.host = host[7:] if host.startswith("::ffff:") else host
        self.log.info("new client connection")


class ModBus(Connection):
    def __init__(self, config):
        modbus = config["modbus"]
        url = parse_url(modbus["url"])
        bind = parse_url(config["listen"]["bind"])
        super().__init__(f"ModBus({url.hostname}:{url.port})", None, None)
        self.host = bind.hostname
        self.port = 502 if bind.port is None else bind.port
        self.modbus_host = url.hostname
        self.modbus_port = url.port
        self.timeout = modbus.get("timeout", None)
        self.connection_time = modbus.get("connection_time", 0)
        self.attempts = max(1, int(modbus.get("attempts") or 2))
        self.rewrite_transaction_id = bool(modbus.get("rewrite_transaction_id"))
        self.timeouts_before_reconnect = max(
            1, int(modbus.get("timeouts_before_reconnect") or 1)
        )
        if self.timeouts_before_reconnect > 1:
            # a late reply on a connection we keep must never look like the
            # reply to a later request: only our own numbering ensures that
            self.rewrite_transaction_id = True
        self.reconnect_delay = float(modbus.get("reconnect_delay") or 0)
        self.request_delay = float(modbus.get("request_delay") or 0)
        self.error_reply = bool(config.get("error_reply"))
        self.unit_id_remapping = config.get("unit_id_remapping") or {}
        self.cache_ttl = float(config.get("cache_ttl") or 0)
        self.clients = {}
        for host, options in (config.get("clients") or {}).items():
            options = options or {}
            ttl = options.get("cache_ttl")
            self.clients[str(host)] = (
                self.cache_ttl if ttl is None else float(ttl),
                parse_priority(options.get("priority")),
            )
        self.stats_interval = float(config.get("stats_interval") or 0)
        self.max_cache_ttl = max(
            [self.cache_ttl] + [ttl for ttl, _ in self.clients.values()]
        )
        self.server = None
        self.lock = PriorityLock()
        self._cache = {}
        self._pending = {}
        self._generation = collections.Counter()
        self._transaction_id = 0
        self._stats = collections.Counter()
        self._busy = 0.0
        self._timeouts = 0
        self._mid_frame = False
        self._closed_at = None
        self._last_exchange = None

    @property
    def address(self):
        if self.server is not None:
            return self.server.sockets[0].getsockname()

    async def open(self):
        self.log.info("connecting to modbus...")
        self.reader, self.writer = await asyncio.open_connection(
            self.modbus_host, self.modbus_port
        )
        self.log.info("connected!")

    async def _read(self):
        """Read a reply from the device"""
        header = await self.reader.readexactly(6)
        # from here on a timeout leaves half a frame behind
        self._mid_frame = True
        size = int.from_bytes(header[4:], "big")
        if size < 2:
            body = await self.reader.readexactly(size)
        else:
            body = await self.reader.readexactly(2)
            if body[1] & 0x80:
                # An exception reply is always unit, function and one code.
                # Some devices announce one byte more than they send: go by
                # the protocol instead of waiting for a byte which never comes
                body += await self.reader.readexactly(1)
                if size != 3:
                    self.log.debug("exception reply announced %d bytes, not 3", size)
                    header = header[:4] + b"\x00\x03"
            else:
                body += await self.reader.readexactly(size - 2)
        self._mid_frame = False
        reply = header + body
        self.log.debug("received %r", reply)
        return reply

    async def connect(self):
        if not self.opened:
            if self.reconnect_delay > 0 and self._closed_at is not None:
                wait = self._closed_at + self.reconnect_delay - time.monotonic()
                if wait > 0:
                    self.log.info("waiting %.1fs before reconnecting", wait)
                    await asyncio.sleep(wait)
            await asyncio.wait_for(self.open(), self.timeout)
            if self.connection_time > 0:
                self.log.info("delay after connect: %s", self.connection_time)
                await asyncio.sleep(self.connection_time)

    async def write_read(self, data, attempts=None, priority=None):
        if attempts is None:
            attempts = self.attempts
        if priority is None:
            priority = PRIORITIES["normal"]
        async with self.lock.hold(priority):
            start = time.monotonic()
            self._stats["device"] += 1
            try:
                for i in range(attempts):
                    try:
                        await self._pace()
                        await self.connect()
                        coro = self._write_read(data)
                        reply = await asyncio.wait_for(coro, self.timeout)
                        self._timeouts = 0
                        return reply
                    except Exception as error:
                        self.log.error(
                            "write_read error [%s/%s]: %r", i + 1, attempts, error
                        )
                        await self._failed(error)
                    finally:
                        self._last_exchange = time.monotonic()
            finally:
                self._busy += time.monotonic() - start

    async def _pace(self):
        """Leave the device the configured pause between two requests"""
        if self.request_delay > 0 and self._last_exchange is not None:
            wait = self._last_exchange + self.request_delay - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)

    async def _failed(self, error):
        """Decide what happens to the device connection after a failure"""
        timed_out = isinstance(error, asyncio.TimeoutError)
        if timed_out and self.opened and not self._mid_frame:
            # The device is connected, it just did not answer in time. A
            # new connection costs some devices far more than the late
            # reply, which is dropped when it arrives.
            self._timeouts += 1
            if self._timeouts < self.timeouts_before_reconnect:
                self.log.info(
                    "no reply in time (%d of %d before reconnecting)",
                    self._timeouts,
                    self.timeouts_before_reconnect,
                )
                return
        self._timeouts = 0
        self._mid_frame = False
        await self.close()
        self._closed_at = time.monotonic()

    def _error_reply(self, request):
        """The modbus way to tell a client that the device did not answer"""
        if len(request) < 8:
            return None
        pdu = bytes([request[6], request[7] | 0x80, GATEWAY_TARGET_FAILED])
        return bytes(request[:4]) + b"\x00\x03" + pdu

    async def _write_read(self, data):
        request = bytes(data)
        if self.rewrite_transaction_id:
            # number the requests ourselves: a late reply to an earlier
            # request can then never be mistaken for the reply to this one,
            # even if two clients happen to use the same transaction id
            self._transaction_id = (self._transaction_id + 1) % 0x10000
            request = self._transaction_id.to_bytes(2, "big") + request[2:]
        await self._write(request)
        while True:
            reply = await self._read()
            if reply[:2] == request[:2]:
                break
            # A reply to an earlier request (which probably timed out).
            # Handing it to this client would shift all following replies
            # by one, so drop it and keep waiting for ours.
            self._stats["discarded"] += 1
            self.log.warning(
                "discarding reply with transaction id 0x%s (expected 0x%s)",
                reply[:2].hex(),
                request[:2].hex(),
            )
        if self.rewrite_transaction_id:
            reply = bytes(data[:2]) + reply[2:]
        return reply

    def client_settings(self, host):
        """Return (cache time to live, priority) for the given client address"""
        default = self.cache_ttl, PRIORITIES["normal"]
        return self.clients.get(host, default)

    def _invalidate(self, unit):
        self._generation[unit] += 1
        for key in [key for key in self._cache if key[0] == unit]:
            del self._cache[key]

    def _store(self, key, body):
        if len(self._cache) >= MAX_CACHE_ENTRIES:
            limit = time.monotonic() - self.max_cache_ttl
            for old in [k for k, (when, _) in self._cache.items() if when < limit]:
                del self._cache[old]
            if len(self._cache) >= MAX_CACHE_ENTRIES:
                self._cache.clear()
        self._cache[key] = time.monotonic(), body

    async def handle_request(self, request, cache_ttl=0, priority=None):
        """Answer one client request: from the cache if the client accepts
        that and the value is young enough, otherwise from the device."""
        request = bytes(request)
        self._stats["requests"] += 1
        if len(request) < 8:
            return await self.write_read(request, priority=priority)
        unit, function = request[6], request[7]
        if function not in READ_FUNCTIONS:
            # Anything which is not a plain read may change the device:
            # forget what we know about it, before and after, so that no
            # value read around the write survives in the cache.
            self._invalidate(unit)
            try:
                return await self.write_read(request, priority=priority)
            finally:
                self._invalidate(unit)
        key = request[6:]
        if cache_ttl > 0:
            entry = self._cache.get(key)
            if entry is not None and time.monotonic() - entry[0] <= cache_ttl:
                self._stats["cached"] += 1
                self.log.debug("answering from cache")
                return request[:2] + entry[1]
            pending = self._pending.get(key)
            if pending is not None:
                # the very same question is being asked right now: share
                # the answer instead of asking the device twice
                body = await asyncio.shield(pending)
                if body is not None:
                    self._stats["shared"] += 1
                    return request[:2] + body
        generation = self._generation[unit]
        future = None
        if key not in self._pending:
            future = asyncio.get_running_loop().create_future()
            self._pending[key] = future
        body = None
        try:
            reply = await self.write_read(request, priority=priority)
            if reply and len(reply) > 7 and generation == self._generation[unit]:
                body = bytes(reply[2:])
                if reply[7] == function and self.max_cache_ttl > 0:
                    # only successful replies are remembered; exception
                    # replies are shared with those waiting, never stored
                    self._store(key, body)
            return reply
        finally:
            if future is not None:
                del self._pending[key]
                if not future.done():
                    future.set_result(body)

    def _transform_request(self, request):
        uid = request[6]
        new_uid = self.unit_id_remapping.setdefault(uid, uid)
        if uid != new_uid:
            request = bytearray(request)
            request[6] = new_uid
            self.log.debug("remapping unit ID %s to %s in request", uid, new_uid)
        return request

    def _transform_reply(self, reply):
        uid = reply[6]
        inverse_unit_id_map = {v: k for k, v in self.unit_id_remapping.items()}
        new_uid = inverse_unit_id_map.setdefault(uid, uid)
        if uid != new_uid:
            reply = bytearray(reply)
            reply[6] = new_uid
            self.log.debug("remapping unit ID %s to %s in reply", uid, new_uid)
        return reply

    async def handle_client(self, reader, writer):
        async with Client(reader, writer) as client:
            cache_ttl, priority = self.client_settings(client.host)
            while True:
                request = await client.read()
                if not request:
                    break
                request = self._transform_request(request)
                reply = await self.handle_request(request, cache_ttl, priority)
                if not reply and self.error_reply:
                    self._stats["errors"] += 1
                    reply = self._error_reply(request)
                if not reply:
                    break
                result = await client.write(self._transform_reply(reply))
                if not result:
                    break

    async def start(self):
        self.server = await asyncio.start_server(
            self.handle_client, self.host, self.port, start_serving=True
        )

    async def stop(self):
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
        await self.close()

    async def serve_forever(self):
        if self.server is None:
            await self.start()
        async with self.server:
            self.log.info("Ready to accept requests on %s:%d", self.host, self.port)
            if self.max_cache_ttl > 0:
                self.log.info(
                    "cache: %ss by default; client settings (cache s, priority): %s",
                    self.cache_ttl,
                    self.clients or "none",
                )
            stats = None
            if self.stats_interval > 0:
                stats = asyncio.ensure_future(self._report_stats())
            try:
                await self.server.serve_forever()
            finally:
                if stats is not None:
                    stats.cancel()

    async def _report_stats(self):
        while True:
            await asyncio.sleep(self.stats_interval)
            stats, self._stats = self._stats, collections.Counter()
            busy, self._busy = self._busy, 0.0
            self.log.info(
                "last %ds: %d requests, %d from cache, %d shared, "
                "%d sent to device (busy %d%% of the time), "
                "%d late replies discarded, %d error replies",
                self.stats_interval,
                stats["requests"],
                stats["cached"],
                stats["shared"],
                stats["device"],
                round(100 * busy / self.stats_interval),
                stats["discarded"],
                stats["errors"],
            )


def load_config(file_name):
    file_name = pathlib.Path(file_name)
    ext = file_name.suffix
    if ext.endswith("toml"):
        from toml import load
    elif ext.endswith("yml") or ext.endswith("yaml"):
        import yaml

        def load(fobj):
            return yaml.load(fobj, Loader=yaml.Loader)

    elif ext.endswith("json"):
        from json import load
    else:
        raise NotImplementedError
    with open(file_name) as fobj:
        return load(fobj)


def prepare_log(config):
    cfg = config.get("logging")
    if not cfg:
        cfg = DEFAULT_LOG_CONFIG
    if cfg:
        cfg.setdefault("version", 1)
        cfg.setdefault("disable_existing_loggers", False)
        logging.config.dictConfig(cfg)
    warnings.simplefilter("always", DeprecationWarning)
    logging.captureWarnings(True)
    return log


def parse_args(args=None):
    parser = argparse.ArgumentParser(
        description="ModBus proxy",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "-c", "--config-file", default=None, type=str, help="config file"
    )
    parser.add_argument("-b", "--bind", default=None, type=str, help="listen address")
    parser.add_argument(
        "--modbus",
        default=None,
        type=str,
        help="modbus device address (ex: tcp://plc.acme.org:502)",
    )
    parser.add_argument(
        "--modbus-connection-time",
        type=float,
        default=0,
        help="delay after establishing connection with modbus before first request",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=10,
        help="modbus connection and request timeout in seconds",
    )
    options = parser.parse_args(args=args)

    if not options.config_file and not options.modbus:
        parser.exit(1, "must give a config-file or/and a --modbus")
    return options


def create_config(args):
    if args.config_file is None:
        assert args.modbus
    config = load_config(args.config_file) if args.config_file else {}
    prepare_log(config)
    log.info("Starting...")
    devices = config.setdefault("devices", [])
    if args.modbus:
        listen = {"bind": ":502" if args.bind is None else args.bind}
        devices.append(
            {
                "modbus": {
                    "url": args.modbus,
                    "timeout": args.timeout,
                    "connection_time": args.modbus_connection_time,
                },
                "listen": listen,
            }
        )
    return config


def create_bridges(config):
    return [ModBus(cfg) for cfg in config["devices"]]


async def start_bridges(bridges):
    coros = [bridge.start() for bridge in bridges]
    await asyncio.gather(*coros)


async def run_bridges(bridges, ready=None):
    async with contextlib.AsyncExitStack() as stack:
        coros = [stack.enter_async_context(bridge) for bridge in bridges]
        await asyncio.gather(*coros)
        await start_bridges(bridges)
        if ready is not None:
            ready.set(bridges)
        coros = [bridge.serve_forever() for bridge in bridges]
        await asyncio.gather(*coros)


async def run(args=None, ready=None):
    args = parse_args(args)
    config = create_config(args)
    bridges = create_bridges(config)
    await run_bridges(bridges, ready=ready)


def main():
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        log.warning("Ctrl-C pressed. Bailing out!")


if __name__ == "__main__":
    main()
