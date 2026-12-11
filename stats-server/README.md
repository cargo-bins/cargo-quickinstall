# cargo-quickinstall stats server

A tiny web server that counts installs. The `cargo-quickinstall` client and
cargo-binstall tell it which crate, version and target someone installed and
how that went, and the cronjob reads those counts back to decide what to
build next. It runs on [fly.io](https://fly.io) as
`cargo-quickinstall-stats-server.fly.dev`, and stores everything in InfluxDB.

```mermaid
flowchart LR
    client["cargo-quickinstall<br/>(--no-binstall)"]
    binstall["cargo-binstall"]
    server["stats server<br/>(fly.io)"]
    influx[("InfluxDB<br/>bucket cargo-quickinstall")]
    cron["cronjob<br/>trigger_package_build.py"]

    client -->|POST /record-install| server
    binstall -->|same| server
    server -->|"one point in counts"| influx
    influx -->|"SQL: installs in the last day"| cron
```

## Endpoints

| Endpoint               | What it does                                                                                                                                       |
| ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET /`                | a line of text pointing here                                                                                                                       |
| `POST /record-install` | writes a point with `count = 1`, tagged with the `crate`, `version`, `target`, `agent` and `status` query parameters. Other parameters are ignored |
| `GET /record-install`  | redirects to `/`                                                                                                                                   |

Before it starts listening, the server writes a point to `startups`, so that
it never serves traffic it can't record.

The statuses that matter to the cronjob are `built-from-source` (sent by the
client) and `not-found` (sent by cargo-binstall): someone wanted a package we
don't have yet, so those crates go to the front of the queue, see
[cronjob_scripts](../cronjob_scripts/README.md).

## Configuration

| Variable        | Where it comes from  |
| --------------- | -------------------- |
| `INFLUX_URL`    | [fly.toml](fly.toml) |
| `INFLUX_ORG`    | [fly.toml](fly.toml) |
| `INFLUX_BUCKET` | [fly.toml](fly.toml) |
| `INFLUX_TOKEN`  | a fly.io secret      |

## Deploy

Pushes to main that change this folder deploy it, through
[deploy-stats-server.yml](../.github/workflows/deploy-stats-server.yml).

To deploy by hand:

```bash
brew install flyctl
flyctl auth login
```

Then:

```bash
fly deploy stats-server
```

## Test

`cargo test` here runs a smoke test against the real InfluxDB when
`INFLUX_TOKEN` is set. It then also needs `INFLUX_URL`, `INFLUX_ORG` and
`INFLUX_BUCKET`.
