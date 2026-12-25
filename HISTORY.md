## History

### Unreleased

* Cache for reads, per client (`cache_ttl`, `clients`): repeated and simultaneous reads reach the device once
* Client priorities: a `high` client is served before waiting others
* `attempts` option: how often a request is tried (default 2, as before)
* Late replies with a wrong transaction id are dropped, not handed to the next client; `rewrite_transaction_id` option
* `timeouts_before_reconnect` option: keep the device connection after a missed reply
* `reconnect_delay` and `request_delay` options: pauses for devices which need them
* `error_reply` option: clients get a modbus exception, not a closed connection, if the device stays silent
* Exception replies with a wrong length no longer block until the timeout
* `stats_interval` option: log a summary of requests, cache use and device load

### 0.6.1 (2021-09-29)

* Change default command line `--modbus-connection-time` from 0.1 to 0
* Add basic unit tests
* Github actions
* Repository cleanup

### 0.5.0 (2021-09-28)

* Add support for multiple devices
* Adapt docker to changes
* Deprecate `--log-config-file` command line parameter

### 0.4.2 (2021-09-23)

* Add connection time delay (fixes #4)

### 0.4.1 (2021-01-26)

* Logging improvements

### 0.4.0 (2021-01-26)

* Logging improvements

### 0.3.0 (2021-01-25)

* More robust server (fixes #2)

### 0.2.0 (2021-01-23)

* Document (README)
* Add docker intructions (fixes #1)
* Fix setup dependencies and meta data

### 0.1.1 (2020-12-02)

* Fix project package

### 0.1.0 (2020-11-11)

* First release on PyPI.
